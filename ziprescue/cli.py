"""Command-line interface for offline inspection and verification.

Commands:
  inspect  <archive> [--gaps TEXT]         parse, report photos and plan
  recover  <archive> --gaps TEXT -o DIR    try CRC-only recovery, write photos
  apply    <archive> --gaps TEXT --block N --block-file F  merge one block
  plan     <archive> --gaps TEXT            print the minimal block set
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from .session import Session, SessionError
from .zipscan import ZipError


def _load(args) -> Session:
    raw = Path(args.archive).read_bytes()
    return Session(raw, gap_text=(args.gaps or ""))


def cmd_inspect(args) -> int:
    session = _load(args)
    print(json.dumps(session.manifest(), ensure_ascii=False, indent=2))
    return 0


def cmd_plan(args) -> int:
    session = _load(args)
    print(json.dumps(session.manifest()["retransmit_plan"], ensure_ascii=False))
    return 0


def cmd_recover(args) -> int:
    session = _load(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    states = session.states()
    written = 0
    for i, st in enumerate(states):
        if st.downloadable and st.recovered is not None:
            name = Path(st.photo.name).name or f"photo-{i}.bin"
            target = out / name
            target.write_bytes(st.recovered)
            print(f"{name}: sha256={hashlib.sha256(st.recovered).hexdigest()}")
            written += 1
        else:
            print(f"{st.photo.name}: {st.status} ({len(st.unfilled)} bytes left)")
    return 0 if written == len(states) else 2


def cmd_apply(args) -> int:
    session = _load(args)
    body = Path(args.block_file).read_bytes()
    result = session.submit_block(args.block, body)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("accepted") else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ziprescue")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inspect"); p.add_argument("archive"); p.add_argument("--gaps", default="")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("plan"); p.add_argument("archive"); p.add_argument("--gaps", default="")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("recover"); p.add_argument("archive"); p.add_argument("--gaps", default="")
    p.add_argument("-o", "--out", required=True)
    p.set_defaults(func=cmd_recover)

    p = sub.add_parser("apply"); p.add_argument("archive"); p.add_argument("--gaps", default="")
    p.add_argument("--block", type=int, required=True)
    p.add_argument("--block-file", required=True)
    p.set_defaults(func=cmd_apply)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (ZipError, SessionError) as exc:
        if isinstance(exc, ZipError):
            print(json.dumps({"ok": False, **exc.as_dict()}, ensure_ascii=False), file=sys.stderr)
        else:
            print(json.dumps(exc.as_dict(), ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
