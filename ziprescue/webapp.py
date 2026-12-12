"""HTTP service for the observatory ZIP32 photo rescue.

Standard library only: runs with `python3 -m ziprescue.webapp` or through
Docker Compose.  Endpoints (all JSON unless noted):

  GET  /                          upload + status page
  POST /api/upload                multipart form (archive, optional gaps)
  GET  /api/sessions              list session ids
  GET  /api/sessions/<id>         manifest: photos, gaps, plan
  POST /api/sessions/<id>/blocks  submit one retransmitted block
  GET  /api/sessions/<id>/photo?index=N  download a restorable photo
  GET  /healthz                   liveness probe

A rejected archive or block never terminates the process; the response
carries the reason and the next request is served normally.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

from .session import BLOCK, Session, SessionError, SessionStore
from .zipscan import ZipError

STORE = SessionStore()
MAX_UPLOAD = int(os.environ.get("ZIPRESCUE_MAX_UPLOAD", str(64 * 1024 * 1024)))

INDEX_HTML_PATH = Path(__file__).with_name("index.html")


def _json_bytes(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _parse_multipart(content_type: str, body: bytes) -> Dict[str, bytes]:
    """Minimal RFC 7578 parser.

    The delimiter is only recognised at a part boundary (CRLF + "--" +
    boundary), so binary payloads that happen to contain the token inside a
    line are not split.
    """
    m = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not m:
        raise SessionError("缺少 multipart boundary", "bad_request")
    delimiter = b"\r\n--" + m.group(1).encode()
    # Normalise the leading delimiter to have the same CRLF prefix.
    if body.startswith(b"--" + m.group(1).encode()):
        body = b"\r\n" + body
    fields: Dict[str, bytes] = {}
    chunks = body.split(delimiter)
    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break  # closing delimiter
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        else:
            continue
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        header_text = head.decode("utf-8", "replace")
        nm = re.search(r'name="([^"]*)"', header_text)
        if not nm:
            continue
        fields[nm.group(1)] = data
    return fields


def _payload_for_block(body: bytes, content_type: str) -> bytes:
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            obj = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SessionError("JSON 请求体无法解析", "bad_request")
        if "data_base64" in obj:
            try:
                return base64.b64decode(obj["data_base64"], validate=True)
            except Exception:
                raise SessionError("data_base64 不是合法 base64", "bad_request")
        if "data_hex" in obj:
            try:
                return bytes.fromhex(obj["data_hex"])
            except ValueError:
                raise SessionError("data_hex 不是合法十六进制", "bad_request")
        raise SessionError("JSON 需包含 data_base64 或 data_hex", "bad_request")
    return body


class Handler(BaseHTTPRequestHandler):
    server_version = "ZipRescue/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args) -> None:  # concise access log
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, ctype: str,
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, _json_bytes(obj), "application/json; charset=utf-8")

    def _read_body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise SessionError("Content-Length 无效", "bad_request")
        if n < 0 or n > MAX_UPLOAD:
            raise SessionError("上传过大", "payload_too_large", 413)
        data = self.rfile.read(n)
        if len(data) != n:
            raise SessionError("请求体被截断", "bad_request")
        return data

    def _error(self, exc: Exception) -> None:
        if isinstance(exc, ZipError):
            self._json(400, {"ok": False, "code": exc.code,
                             "message": exc.message, "offset": exc.offset,
                             "hint": "坏包已拒绝，服务继续接收新包。"})
        elif isinstance(exc, SessionError):
            self._json(exc.status, exc.as_dict())
        else:
            traceback.print_exc()
            self._json(500, {"ok": False, "code": "internal_error",
                             "message": "内部错误，服务继续运行"})

    # -------------------------------------------------------------- routing
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                html = INDEX_HTML_PATH.read_bytes()
                self._send(200, html, "text/html; charset=utf-8")
            elif path == "/healthz":
                self._json(200, {"ok": True, "sessions": STORE.count()})
            elif path == "/api/sessions":
                self._json(200, {"ok": True, "sessions": STORE.ids()})
            elif re.fullmatch(r"/api/sessions/[0-9a-f]+", path):
                sid = path.rsplit("/", 1)[-1]
                session = STORE.get(sid)
                self._json(200, session.manifest())
            elif re.fullmatch(r"/api/sessions/[0-9a-f]+/photo", path):
                sid = path.split("/")[3]
                session = STORE.get(sid)
                try:
                    idx = int(query.get("index", ["0"])[0])
                except ValueError:
                    raise SessionError("index 必须是整数", "bad_request")
                name, payload = session.photo_bytes(idx)
                self._send(200, payload, "application/octet-stream", {
                    "Content-Disposition": _content_disposition(name),
                    "X-Photo-SHA256": _sha256(payload),
                })
            else:
                self._json(404, {"ok": False, "code": "not_found",
                                 "message": "路径不存在"})
        except Exception as exc:  # never let a bad request kill the server
            self._error(exc)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_body()
            if path == "/api/upload":
                self._handle_upload(body)
            elif re.fullmatch(r"/api/sessions/[0-9a-f]+/blocks", path):
                sid = path.split("/")[3]
                session = STORE.get(sid)
                block_no = _block_number(self.headers, parse_qs(parsed.query))
                payload = _payload_for_block(body, self.headers.get("Content-Type", ""))
                result = session.submit_block(block_no, payload)
                self._json(200 if result.get("accepted") else 409, result)
            else:
                self._json(404, {"ok": False, "code": "not_found",
                                 "message": "路径不存在"})
        except Exception as exc:
            self._error(exc)

    # --------------------------------------------------------------- upload
    def _handle_upload(self, body: bytes) -> None:
        ctype = self.headers.get("Content-Type", "")
        gaps_text = ""
        if ctype.startswith("multipart/form-data"):
            fields = _parse_multipart(ctype, body)
            raw = fields.get("archive")
            if not raw:
                raise SessionError("缺少 archive 文件字段", "bad_request")
            gaps_text = fields.get("gaps", b"").decode("utf-8", "replace").strip()
            if "gaps_file" in fields:
                extra = fields["gaps_file"].decode("utf-8", "replace").strip()
                gaps_text = (gaps_text + " " + extra).strip()
        else:
            raw = body
            gaps_text = self.headers.get("X-Missing-Bytes", "")
        if not raw:
            raise SessionError("空包", "bad_request")
        session = Session(raw, gap_text=gaps_text)
        STORE.add(session)
        result = session.manifest()
        result["upload"] = {
            "bytes": len(raw),
            "gap_text": gaps_text,
            "warnings": session.parsed.warnings,
        }
        self._json(201, result)


def _block_number(headers, query) -> int:
    raw = None
    if "block" in query:
        raw = query["block"][0]
    elif headers.get("X-Block-Number") is not None:
        raw = headers.get("X-Block-Number")
    if raw is None:
        raise SessionError("缺少块号（?block=N 或 X-Block-Number）", "bad_request")
    try:
        return int(str(raw), 0)
    except ValueError:
        raise SessionError(f"块号 {raw!r} 不是整数", "bad_request")


def _content_disposition(name: str) -> str:
    safe = name.replace('"', "_").replace("\\", "_").replace("/", "_")
    ascii_fallback = safe.encode("ascii", "replace").decode("ascii")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{_quote(safe)}'


def _quote(s: str) -> str:
    from urllib.parse import quote

    return quote(s, safe="")


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def make_server(host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="ZIP32 photo rescue web service")
    ap.add_argument("--host", default=os.environ.get("ZIPRESCUE_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("ZIPRESCUE_PORT", "8080")))
    args = ap.parse_args(argv)
    srv = make_server(args.host, args.port)
    print(f"ZipRescue listening on http://{args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
