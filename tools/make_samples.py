#!/usr/bin/env python3
"""Build the demonstration archives: one good pair, three broken packages.

Good sample: two JPEG photos, five missing bytes each, with all ten gaps
inside a single 256-byte block shared by both payloads -- resending that one
block restores both photos at once.

Bad samples exercise the three reportable failures: wrong header signature,
length out of bounds, and truncation.

Run:  python3 tools/make_samples.py [--out samples]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import struct
import zipfile
import zlib
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(ROOT))

from ziprescue.session import BLOCK  # noqa: E402
from ziprescue.zipscan import scan_zip  # noqa: E402

DEFAULT_OUT = ROOT / "samples"


def make_jpeg(label: str, size: int) -> bytes:
    """A valid-looking JPEG of an exact size, unique per label.

    Starts with SOI/APP0 and ends with EOI; the middle is deterministic
    pseudo-random filler so the archive is reproducible byte-for-byte.
    """
    if size < 32:
        raise ValueError("size too small")
    seed = zlib.crc32(label.encode()) & 0xFFFFFFFF
    out = bytearray()
    x = seed
    for _ in range(size):
        x = (1103515245 * x + 12345) & 0x7FFFFFFF
        out.append((x >> 17) & 0xFF)
    out[0:4] = b"\xff\xd8\xff\xe0"
    out[4:8] = b"JFIF"
    out[8:10] = b"\x00\x01"
    out[-2:] = b"\xff\xd9"
    return bytes(out)


def build_zip(items) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for name, payload in items:
            zf.writestr(name, payload)
    return buf.getvalue()


def ranges(positions: List[int]) -> List[dict]:
    out: List[dict] = []
    for p in sorted(set(positions)):
        if out and p == out[-1]["offset"] + out[-1]["length"]:
            out[-1]["length"] += 1
        else:
            out.append({"offset": p, "length": 1})
    return out


def choose_good_layout(archive: bytes):
    """Find 5+5 missing bytes in one block shared by both photo payloads."""
    parsed = scan_zip(archive)
    pa, pb = parsed.photos
    # A block fully inside both payloads: requires payloads to overlap in
    # block-aligned terms, which happens when each photo is at least one
    # block and their ranges share a block.  Since files are consecutive,
    # look for a block containing the tail of A and the head of B.
    candidates = []
    for block in range(0, (len(archive) + BLOCK - 1) // BLOCK):
        start = block * BLOCK
        end = start + BLOCK
        a_pos = [p for p in range(max(start, pa.data_offset), min(end, pa.data_end))]
        b_pos = [p for p in range(max(start, pb.data_offset), min(end, pb.data_end))]
        if len(a_pos) >= 5 and len(b_pos) >= 5:
            candidates.append((block, a_pos, b_pos))
    if not candidates:
        return None
    # Prefer a block where both photos have plenty of room.
    block, a_pos, b_pos = max(candidates, key=lambda c: min(len(c[1]), len(c[2])))
    a_gaps = a_pos[:5]
    b_gaps = b_pos[-5:]
    return block, a_gaps, b_gaps


def build_good(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    # Photo A is large; photo B starts near the end of A so they share a block.
    a = make_jpeg("ridge-camera-a", 1000)
    b = make_jpeg("ridge-camera-b", 900)
    archive = build_zip([("ridge-camera-a.jpg", a), ("ridge-camera-b.jpg", b)])
    parsed = scan_zip(archive)
    pa, pb = parsed.photos
    layout = choose_good_layout(archive)
    if layout is not None:
        block, a_gaps, b_gaps = layout
    else:
        # Construct overlap deliberately: shrink each file to less than a
        # block and rely on the shared boundary block.  If payloads cannot
        # share a block at all, fall back to the two-photo variant where a
        # single block still fixes both by choosing photos that do overlap.
        raise RuntimeError("no shared block between photos; adjust sizes")

    gaps = sorted(set(a_gaps) | set(b_gaps))
    missing = bytearray(archive)
    for p in gaps:
        missing[p] = 0

    (out_dir / "two_photos_5_bytes_each.zip").write_bytes(bytes(missing))
    # also keep the pristine archive so tests can verify byte-exact recovery
    (out_dir / "two_photos_5_bytes_each.original.zip").write_bytes(archive)
    # the single retransmission block, as it appears in the pristine archive
    block_span = (block * BLOCK, min((block + 1) * BLOCK, len(archive)))
    block_bytes = archive[block_span[0]:block_span[1]]
    (out_dir / f"block_{block}.bin").write_bytes(block_bytes)
    meta = {
        "archive": "two_photos_5_bytes_each.zip",
        "original_archive": "two_photos_5_bytes_each.original.zip",
        "original_size": len(archive),
        "block_size": BLOCK,
        "photos": [
            {
                "name": pa.name,
                "data_offset": pa.data_offset,
                "size": pa.size,
                "crc32": f"{pa.crc:08x}",
                "sha256": hashlib.sha256(a).hexdigest(),
            },
            {
                "name": pb.name,
                "data_offset": pb.data_offset,
                "size": pb.size,
                "crc32": f"{pb.crc:08x}",
                "sha256": hashlib.sha256(b).hexdigest(),
            },
        ],
        "missing_offsets": gaps,
        "missing_ranges": ranges(gaps),
        "missing_per_photo": {
            pa.name: len(a_gaps),
            pb.name: len(b_gaps),
        },
        "plan_blocks": [block],
        "plan_block_span": list(block_span),
        "plan_block_file": f"block_{block}.bin",
        "plan_block_sha256": hashlib.sha256(block_bytes).hexdigest(),
        "plan_block_hex": block_bytes.hex(),
        "gap_text": ", ".join(str(p) for p in gaps),
    }
    (out_dir / "two_photos_5_bytes_each.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return meta


def build_bad(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    a = make_jpeg("bad-a", 700)
    b = make_jpeg("bad-b", 700)
    good = build_zip([("photo-a.jpg", a), ("photo-b.jpg", b)])
    parsed = scan_zip(good)
    meta = {}

    # 1) Header signature error: first local header signature corrupted.
    bad_sig = bytearray(good)
    bad_sig[0:4] = b"PX\x03\x04"
    (out_dir / "bad_header_signature.zip").write_bytes(bytes(bad_sig))
    meta["bad_header_signature.zip"] = {
        "expected": "bad_header_signature",
        "description": "包首本地文件头签名被改写，扫描应立即拒绝并报告签名错误。",
        "corruption": {"offset": 0, "original": "504b0304", "now": bytes(bad_sig[0:4]).hex()},
    }

    # 2) Length out of bounds: enlarge one entry's declared uncompressed size
    #    in BOTH local and central headers so the declaration points past EOF.
    bad_len = bytearray(good)
    pa = parsed.photos[0]
    huge = pa.size + 10_000_000
    struct.pack_into("<I", bad_len, pa.header_offset + 22, huge)  # local uncomp
    struct.pack_into("<I", bad_len, pa.header_offset + 18, huge)  # local comp
    cd_entry = parsed.cd_offset  # first central directory entry
    struct.pack_into("<I", bad_len, cd_entry + 20, huge)          # central comp
    struct.pack_into("<I", bad_len, cd_entry + 24, huge)          # central uncomp
    (out_dir / "bad_length_out_of_bounds.zip").write_bytes(bytes(bad_len))
    meta["bad_length_out_of_bounds.zip"] = {
        "expected": "length_out_of_bounds",
        "description": "照片声明的长度被改大，正文结束位置越过包尾/中央目录。",
        "corruption": {
            "entry": pa.name,
            "declared_size": huge,
            "archive_length": len(good),
        },
    }

    # 3) Truncation: cut the archive in the middle of the photo data.
    cut = parsed.photos[0].data_offset + pa.size // 2
    (out_dir / "bad_truncated.zip").write_bytes(good[:cut])
    meta["bad_truncated.zip"] = {
        "expected": "truncated_archive",
        "description": "包在照片正文中间被截断，缺少正文尾部、中央目录和结尾记录。",
        "corruption": {"kept_bytes": cut, "original_bytes": len(good)},
    }

    (out_dir / "bad_cases.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    out = Path(args.out)
    good = build_good(out / "good")
    bad = build_bad(out / "bad")
    print("good:", good["archive"], "photos:", [p["name"] for p in good["photos"]],
          "gaps:", len(good["missing_offsets"]), "plan:", good["plan_blocks"])
    print("bad:", ", ".join(sorted(bad)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
