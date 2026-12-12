#!/usr/bin/env python3
"""Self-test: exercises the whole flow against a fresh HTTP server.

Starts the service on an ephemeral port (or uses `--base-url` for a running
Docker container), uploads the good sample, reads the plan, submits the
planned block, downloads both photos and verifies SHA-256, rejects a
conflicting block, and submits all three bad archives.

Outputs a JSON report to --out-dir (default $SOLO_CHECK_OUTPUT_DIR, else
a fresh mktemp directory).

Usage:
  python3 tools/selftest.py                       # in-process server
  python3 tools/selftest.py --base-url http://127.0.0.1:8080
  python3 tools/selftest.py --out-dir /tmp/report
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def default_out_dir() -> Path:
    env = os.environ.get("SOLO_CHECK_OUTPUT_DIR")
    if env:
        return Path(env)
    return Path(tempfile.mkdtemp(prefix="solo-check."))


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def _open(self, req):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def get(self, path):
        return self._open(urllib.request.Request(self.base + path))

    def post(self, path, data, ctype):
        req = urllib.request.Request(
            self.base + path, data=data, headers={"Content-Type": ctype}, method="POST"
        )
        return self._open(req)

    def upload(self, payload: bytes, gaps: str = ""):
        boundary = "----selftest" + uuid.uuid4().hex
        body = io.BytesIO()
        body.write(f"--{boundary}\r\n".encode())
        body.write(
            b'Content-Disposition: form-data; name="archive"; filename="sample.zip"\r\n'
            b"Content-Type: application/zip\r\n\r\n"
        )
        body.write(payload)
        body.write(b"\r\n")
        body.write(f"--{boundary}\r\n".encode())
        body.write(b'Content-Disposition: form-data; name="gaps"\r\n\r\n')
        body.write(gaps.encode())
        body.write(b"\r\n")
        body.write(f"--{boundary}--\r\n".encode())
        return self.post("/api/upload", body.getvalue(),
                         f"multipart/form-data; boundary={boundary}")

    def block(self, sid: str, number: int, payload: bytes):
        return self.post(
            f"/api/sessions/{sid}/blocks?block={number}",
            payload, "application/octet-stream",
        )


def jload(resp):
    status, _h, body = resp
    return status, json.loads(body.decode("utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--include-truth", action="store_true",
                    help="embed sample truth metadata in the report")
    args = ap.parse_args(argv)
    out_dir = Path(args.out_dir) if args.out_dir else default_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    server = None
    if args.base_url:
        base = args.base_url
    else:
        from ziprescue import webapp

        server = webapp.make_server("127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

    c = Client(base)
    report = {"base_url": base, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "checks": [], "ok": True}

    def check(name, cond, detail=""):
        report["checks"].append({"name": name, "pass": bool(cond), "detail": detail})
        if not cond:
            report["ok"] = False

    try:
        status, _h, h = c.get("/healthz")
        check("healthz", status == 200 and json.loads(h)["ok"])

        meta = json.loads((ROOT / "samples/good/two_photos_5_bytes_each.json").read_text("utf-8"))
        missing = (ROOT / "samples/good/two_photos_5_bytes_each.zip").read_bytes()
        original = (ROOT / "samples/good/two_photos_5_bytes_each.original.zip").read_bytes()

        status, m = jload(c.upload(missing, ", ".join(map(str, meta["missing_offsets"]))))
        check("upload good sample", status == 201, f"status={status}")
        sid = m["session_id"]
        per = {p["name"]: p["missing_bytes"] for p in m["photos"]}
        check("two photos, 5 bytes each", sorted(per.values()) == [5, 5], per)
        plan = m["retransmit_plan"]["blocks"]
        check("minimal plan is one block", plan == meta["plan_blocks"], plan)
        check("photos not downloadable before repair",
              not any(p["downloadable"] for p in m["photos"]))

        status, m0 = jload(c.get(f"/api/sessions/{sid}/photo?index=0"))
        check("pre-repair download refused", status == 409, f"status={status}")

        # Reject a conflicting block: flip one received byte of a non-gap block.
        total = (len(original) + 255) // 256
        victim = next(b for b in range(total) if b not in plan)
        start = victim * 256
        bad = bytearray(original[start:start + 256])
        bad[0] ^= 0xFF
        status, r = jload(c.block(sid, victim, bytes(bad)))
        check("conflicting block rejected", status == 409 and not r["accepted"], r.get("message"))
        status, m1 = jload(c.get(f"/api/sessions/{sid}"))
        check("progress unchanged after rejection",
              m1["gaps"]["missing_bytes"] == 10 and m1["received_blocks"] == [])

        for block in plan:
            status, r = jload(c.block(sid, block, original[block * 256:(block + 1) * 256]))
            check(f"block {block} accepted", status == 200 and r["accepted"], r.get("message"))

        status, m2 = jload(c.get(f"/api/sessions/{sid}"))
        check("all photos downloadable", all(p["downloadable"] for p in m2["photos"]),
              [p["status"] for p in m2["photos"]])
        for i, pmeta in enumerate(meta["photos"]):
            status, hdrs, data = c.get(f"/api/sessions/{sid}/photo?index={i}")
            got = hashlib.sha256(data).hexdigest()
            check(f"download {pmeta['name']} matches", status == 200 and got == pmeta["sha256"],
                  f"sha256={got}")

        expected_bad = {
            "bad_header_signature.zip": "bad_header_signature",
            "bad_length_out_of_bounds.zip": "length_out_of_bounds",
            "bad_truncated.zip": "truncated_archive",
        }
        for name, code in expected_bad.items():
            payload = (ROOT / "samples/bad" / name).read_bytes()
            status, m3 = jload(c.upload(payload))
            check(f"bad archive {name} -> {code}", status == 400 and m3.get("code") == code,
                  m3.get("message"))
        status, _h, h = c.get("/healthz")
        check("service alive after bad archives", status == 200 and json.loads(h)["ok"])

        report["session_id"] = sid
        report["plan"] = plan
        if args.include_truth:
            report["truth"] = meta
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    (out_dir / "selftest_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
