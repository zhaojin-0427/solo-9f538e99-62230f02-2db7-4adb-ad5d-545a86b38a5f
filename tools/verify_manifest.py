#!/usr/bin/env python3
"""Independent verifier for a session manifest captured from the service.

Checks, purely from the archive bytes and the gap list (never trusting the
service's own recovery code):

  1. Every reported photo (name/offset/size/CRC) matches an independent ZIP
     parse.
  2. Every gap lies inside a photo payload and involves <= 12 blocks.
  3. For each photo: number of missing bytes and whether CRC alone yields a
     unique completion (rank test implemented here, with a small standalone
     GF(2) solver).
  4. The reported plan is sufficient (simulate filling the planned blocks
     from --original) and minimal (try every smaller subset).

Usage:
  python3 tools/verify_manifest.py --manifest m.json --archive bad.zip \
      --gaps "1,2" [--original pristine.zip]

Exit code 0 on agreement, 1 otherwise.  Prints a JSON verdict.
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BLOCK = 256


def table():
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ (0xEDB88320 if c & 1 else 0)
        t.append(c)
    return t


TAB = table()


def crc32(b: bytes) -> int:
    c = 0xFFFFFFFF
    for x in b:
        c = TAB[(c ^ x) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def _step_zero(c: int) -> int:
    return TAB[c & 0xFF] ^ (c >> 8)


def _apply(cols, v):
    o = 0
    i = 0
    while v:
        if v & 1:
            o ^= cols[i]
        v >>= 1
        i += 1
    return o


def _mul(a, b):
    return [_apply(a, c) for c in b]


class Shift:
    def __init__(self, n):
        base = [_step_zero(1 << j) for j in range(32)]
        self.p = [base]
        for _ in range(max(1, n.bit_length())):
            self.p.append(_mul(self.p[-1], self.p[-1]))

    def go(self, v, n):
        k = 0
        while n:
            if n & 1:
                v = _apply(self.p[k], v)
            n >>= 1
            k += 1
        return v


def columns(length: int, positions: Sequence[int]) -> List[Tuple[int, int, int]]:
    sh = Shift(length)
    out = []
    for pos in positions:
        steps = length - 1 - pos
        for bit in range(8):
            out.append((pos, bit, sh.go(TAB[1 << bit], steps)))
    return out


def rank_and_consistent(cols, target) -> Tuple[int, bool]:
    basis = [0] * 32
    rank = 0
    for _p, _b, col in cols:
        x = col
        while x:
            k = x.bit_length() - 1
            if basis[k]:
                x ^= basis[k]
            else:
                basis[k] = x
                rank += 1
                break
    rem = target
    while rem:
        k = rem.bit_length() - 1
        if basis[k]:
            rem ^= basis[k]
        else:
            return rank, False
    return rank, True


def parse_zip_exact(data: bytes) -> List[Dict[str, object]]:
    """Parse via zipfile, but read local headers manually for exact offsets."""
    out = []
    with zipfile.ZipFile(io_bytes(data)) as zf:
        for info in zf.infolist():
            hdr = info.header_offset
            (sig, ver, flags, method, mtime, mdate, crc, csize, usize,
             nlen, elen) = struct.unpack_from("<IHHHHHIIIHH", data, hdr)
            assert sig == 0x04034B50, "bad local signature"
            name = data[hdr + 30:hdr + 30 + nlen].decode("utf-8", "replace")
            doff = hdr + 30 + nlen + elen
            out.append({
                "name": name,
                "header_offset": hdr,
                "data_offset": doff,
                "size": usize,
                "csize": csize,
                "crc32": f"{crc:08x}",
                "method": method,
                "flags": flags,
            })
    return out


def io_bytes(data: bytes):
    import io

    return io.BytesIO(data)


def photo_uniqueness(size: int, payload: bytes, local_missing: Sequence[int],
                     crc: int) -> Dict[str, object]:
    if not local_missing:
        return {"missing": 0, "unique": crc32(payload) == crc, "consistent": crc32(payload) == crc}
    cols = columns(size, local_missing)
    target = (crc ^ crc32(payload)) & 0xFFFFFFFF
    rank, cons = rank_and_consistent(cols, target)
    bits = 8 * len(local_missing)
    return {"missing": len(local_missing), "bits": bits, "rank": rank,
            "consistent": cons, "unique": cons and bits <= 32 and rank == bits}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--archive", required=True)
    ap.add_argument("--gaps", default="")
    ap.add_argument("--original", default=None,
                    help="pristine archive (enables plan minimality check)")
    ap.add_argument("--filled", default="",
                    help="comma-separated block numbers already accepted by the service")
    args = ap.parse_args(argv)

    manifest = json.loads(Path(args.manifest).read_text("utf-8"))
    data = Path(args.archive).read_bytes()
    gaps: List[int] = []
    if args.gaps:
        for tok in args.gaps.replace(",", " ").split():
            if "-" in tok:
                a, b = tok.split("-", 1)
                gaps.extend(range(int(a), int(b) + 1))
            else:
                gaps.append(int(tok))
    gaps = sorted(set(gaps))

    verdict = {"ok": True, "problems": [], "photos": [], "plan": {}}

    def problem(msg):
        verdict["ok"] = False
        verdict["problems"].append(msg)

    try:
        photos = parse_zip_exact(data)
    except Exception as exc:
        problem(f"independent parse failed: {exc}")
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 1

    served = manifest.get("photos", [])
    if len(served) != len(photos):
        problem(f"photo count differs: service={len(served)} file={len(photos)}")
    for s, f in zip(served, photos):
        for key in ("name", "data_offset", "size"):
            if s.get(key) != f.get(key):
                problem(f"{f['name']}: {key} differs ({s.get(key)} != {f.get(key)})")
        if s.get("crc32") != f["crc32"]:
            problem(f"{f['name']}: crc32 differs")

    payload = bytearray(data)
    in_payload = set()
    for f in photos:
        in_payload.update(range(f["data_offset"], f["data_offset"] + f["size"]))
    for g in gaps:
        if g not in in_payload:
            problem(f"gap {g} outside payloads")
    blocks = {g // BLOCK for g in gaps}
    if len(blocks) > 12:
        problem(f"{len(blocks)} gap blocks > 12")

    # Simulated work buffer: gaps zeroed, then accepted blocks overlaid from
    # the pristine archive when available.
    work = bytearray(data)
    for g in gaps:
        work[g] = 0
    filled = {int(x) for x in args.filled.replace(",", " ").split()} if args.filled else set()
    if filled and not args.original:
        problem("--filled needs --original to replay accepted blocks")
    if args.original:
        orig_all = Path(args.original).read_bytes()
        for b in sorted(filled):
            st = b * BLOCK
            en = min(st + BLOCK, len(orig_all))
            work[st:en] = orig_all[st:en]

    per_photo = {}
    for f, s in zip(photos, served):
        local = [g - f["data_offset"] for g in gaps
                 if f["data_offset"] <= g < f["data_offset"] + f["size"]
                 and g // BLOCK not in filled]
        buf = bytes(work[f["data_offset"]:f["data_offset"] + f["size"]])
        info = photo_uniqueness(f["size"], buf, local, int(f["crc32"], 16))
        per_photo[f["name"]] = {"local_missing": local, **info}
        expect_status = ("complete" if info["missing"] == 0 else
                         "restorable" if info["unique"] else "pending")
        got = s.get("status")
        if got != expect_status:
            problem(f"{f['name']}: status {got} != expected {expect_status}")
        if s.get("missing_bytes") != info["missing"]:
            problem(f"{f['name']}: missing_bytes {s.get('missing_bytes')} != {info['missing']}")

    verdict["photos"] = per_photo

    # Plan sufficiency/minimality, only possible with the pristine archive.
    if args.original:
        orig = Path(args.original).read_bytes()
        plan = manifest.get("retransmit_plan", {}).get("blocks", [])
        gap_blocks = sorted(b for b in blocks if b not in filled)

        def works(chosen: Set[int]) -> bool:
            w = bytearray(work)
            for b in chosen:
                s = b * BLOCK
                e = min(s + BLOCK, len(orig))
                w[s:e] = orig[s:e]
            for f in photos:
                abs_gaps = [g for g in gaps
                            if f["data_offset"] <= g < f["data_offset"] + f["size"]]
                remaining = [g - f["data_offset"] for g in abs_gaps
                             if g // BLOCK not in chosen and g // BLOCK not in filled]
                buf = bytes(w[f["data_offset"]:f["data_offset"] + f["size"]])
                info = photo_uniqueness(f["size"], buf, remaining, int(f["crc32"], 16))
                if info["missing"] > 0 and not info["unique"]:
                    return False
            return True

        suff = works(set(plan))
        verdict["plan"]["sufficient"] = suff
        if not suff:
            problem("reported plan does not make all photos unique")
        best: Optional[Set[int]] = set() if works(set()) else None
        n = len(gap_blocks)
        for mask in range(1, 1 << n):
            subset = {gap_blocks[i] for i in range(n) if mask >> i & 1}
            if best is not None and len(subset) >= len(best):
                continue
            if works(subset):
                best = subset
        verdict["plan"]["reported"] = plan
        verdict["plan"]["minimum_size"] = len(best) if best is not None else None
        verdict["plan"]["minimum_example"] = sorted(best) if best else []
        if best is None:
            problem("no subset of gap blocks restores all photos")
        elif len(plan) != len(best):
            problem(f"plan size {len(plan)} != minimum {len(best)}")

    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    return 0 if verdict["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
