"""Recovery session: gap accounting, CRC recovery, block retransmission plan."""

from __future__ import annotations

import threading
import time
import uuid
import zlib
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import crcsolve
from .zipscan import Photo, ZipError, scan_zip

BLOCK = 256
MAX_GAP_BLOCKS = 12
MAX_GAP_BYTES = MAX_GAP_BLOCKS * BLOCK  # all gaps fit inside 12 blocks

STATUS_RESTORABLE = "restorable"      # unique completion known
STATUS_PENDING = "pending"            # consistent, but not unique yet
STATUS_INCONSISTENT = "inconsistent"  # no completion (bad annotation)
STATUS_COMPLETE = "complete"          # no missing bytes at all


def block_of(pos: int) -> int:
    return pos // BLOCK


def parse_gaps(text: str, limit: int) -> List[int]:
    """Parse a gap annotation into sorted byte offsets.

    Accepted tokens (separated by commas, semicolons or whitespace):
      123          single byte
      123-130      inclusive range
      123:8        offset : length
    """
    if text is None:
        return []
    # '#' starts a comment to end of line; separators are comma/semicolon/space.
    lines = [line.split("#", 1)[0] for line in str(text).splitlines()]
    raw = " ".join(lines).replace(",", " ").replace(";", " ").split()
    positions: Set[int] = set()
    for token in raw:
        token = token.strip()
        if not token:
            continue
        try:
            if "-" in token:
                a, b = token.split("-", 1)
                start, end = int(a, 0), int(b, 0)
                if end < start:
                    raise ValueError
                rng = range(start, end + 1)
            elif ":" in token:
                a, b = token.split(":", 1)
                start, length = int(a, 0), int(b, 0)
                if length <= 0:
                    raise ValueError
                rng = range(start, start + length)
            else:
                start = int(token, 0)
                rng = range(start, start + 1)
        except ValueError:
            raise ValueError(f"无法解析的缺口标注: {token!r}")
        for p in rng:
            if p < 0 or p >= limit:
                raise ValueError(f"缺口偏移 {p} 超出包长 {limit}")
            positions.add(p)
            if len(positions) > MAX_GAP_BYTES:
                raise ValueError(
                    f"缺口字节过多（上限 {MAX_GAP_BYTES}，即 {MAX_GAP_BLOCKS} 个块）"
                )
    return sorted(positions)


def positions_to_ranges(positions: Iterable[int]) -> List[Dict[str, int]]:
    out: List[Dict[str, int]] = []
    for p in sorted(set(positions)):
        if out and p == out[-1]["offset"] + out[-1]["length"]:
            out[-1]["length"] += 1
        else:
            out.append({"offset": p, "length": 1})
    return out


@dataclass
class PhotoState:
    photo: Photo
    gaps: List[int]                 # global offsets, sorted
    unfilled: List[int]             # global offsets still zero-filled
    status: str
    recovered: Optional[bytes] = None

    @property
    def downloadable(self) -> bool:
        return self.status in (STATUS_RESTORABLE, STATUS_COMPLETE)

    def as_dict(self, session_id: str) -> dict:
        d = self.photo.as_dict()
        d.update(
            {
                "missing_bytes": len(self.unfilled),
                "missing_ranges": positions_to_ranges(self.unfilled),
                "status": self.status,
                "downloadable": self.downloadable,
                "download_url": (
                    f"/api/sessions/{session_id}/photo?index={self.photo.index}"
                    if self.downloadable else None
                ),
            }
        )
        return d


class SessionError(Exception):
    def __init__(self, message: str, code: str = "session_error", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status

    def as_dict(self) -> dict:
        return {"ok": False, "code": self.code, "message": self.message}


class Session:
    """One uploaded archive plus its (possibly zero-filled) gap annotation."""

    def __init__(self, raw: bytes, gap_text: str = "", gaps: Optional[Sequence[int]] = None):
        self.id = uuid.uuid4().hex
        self.created = time.time()
        self.lock = threading.RLock()
        self.original = bytes(raw)
        self.parsed = scan_zip(self.original)  # raises ZipError
        self.length = len(self.original)
        self.total_blocks = (self.length + BLOCK - 1) // BLOCK

        if gaps is not None:
            positions = sorted({int(p) for p in gaps})
            for p in positions:
                if not 0 <= p < self.length:
                    raise SessionError(f"缺口偏移 {p} 超出包长 {self.length}", "bad_gaps")
            self.gaps: Set[int] = set(positions)
        else:
            try:
                self.gaps = set(parse_gaps(gap_text, self.length))
            except ValueError as exc:
                raise SessionError(str(exc), "bad_gaps")

        self._validate_gaps()
        self.work = bytearray(self.original)
        for p in self.gaps:
            self.work[p] = 0
        self.filled: Set[int] = set()
        self.accepted_blocks: Set[int] = set()
        self.events: List[dict] = []

    # ------------------------------------------------------------------ gaps
    def _validate_gaps(self) -> None:
        if not self.gaps:
            return
        # Interval membership (never materialise a byte set: archives can be
        # tens of megabytes).
        intervals = sorted((p.data_offset, p.data_end) for p in self.parsed.photos)

        def inside(pos: int) -> bool:
            lo, hi = 0, len(intervals) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                start, end = intervals[mid]
                if pos < start:
                    hi = mid - 1
                elif pos >= end:
                    lo = mid + 1
                else:
                    return True
            return False

        stray = [p for p in sorted(self.gaps) if not inside(p)]
        if stray:
            raise SessionError(
                f"缺口偏移 {stray[0]} 不在任何照片正文内", "bad_gaps"
            )
        gap_blocks = {block_of(p) for p in self.gaps}
        if len(gap_blocks) > MAX_GAP_BLOCKS:
            raise SessionError(
                f"缺口涉及 {len(gap_blocks)} 个 256 字节块，超过上限 {MAX_GAP_BLOCKS}",
                "bad_gaps",
            )

    def gaps_of(self, photo: Photo) -> List[int]:
        return sorted(p for p in self.gaps if photo.data_offset <= p < photo.data_end)

    # -------------------------------------------------------------- recovery
    def _payload(self, photo: Photo, work: Optional[bytearray] = None) -> bytes:
        buf = self.work if work is None else work
        return bytes(buf[photo.data_offset:photo.data_end])

    def _photo_state(self, photo: Photo, work: Optional[bytearray] = None,
                     filled: Optional[Set[int]] = None) -> PhotoState:
        filled = self.filled if filled is None else filled
        gaps = self.gaps_of(photo)
        unfilled = [p for p in gaps if p not in filled]
        payload = self._payload(photo, work)
        local = [p - photo.data_offset for p in unfilled]

        if not local:
            ok = (zlib.crc32(payload) & 0xFFFFFFFF) == photo.crc
            status = STATUS_COMPLETE if ok else STATUS_INCONSISTENT
            return PhotoState(photo, gaps, [], status,
                              payload if ok else None)
        if len(local) <= 4:
            info = crcsolve.analyze(photo.size, payload, local, photo.crc)
            if info["consistent"] and info["unique"]:
                sol = crcsolve.solve(photo.size, payload, local, photo.crc)
                if sol is not None:
                    return PhotoState(photo, gaps, unfilled, STATUS_RESTORABLE, sol)
            if not info["consistent"]:
                return PhotoState(photo, gaps, unfilled, STATUS_INCONSISTENT)
            return PhotoState(photo, gaps, unfilled, STATUS_PENDING)
        # More than 4 unknown bytes: at most 32 independent equations, so the
        # photo can never be unique.  Consistency is normally guaranteed for
        # a large gap set (the CRC map spans all 32 bits); the explicit span
        # test only runs for pathological rank-deficient layouts.
        info = crcsolve.analyze(photo.size, payload, local, photo.crc, full=False)
        if not info["consistent"]:
            return PhotoState(photo, gaps, unfilled, STATUS_INCONSISTENT)
        return PhotoState(photo, gaps, unfilled, STATUS_PENDING)

    def states(self, work: Optional[bytearray] = None,
               filled: Optional[Set[int]] = None) -> List[PhotoState]:
        return [self._photo_state(p, work, filled) for p in self.parsed.photos]

    # ------------------------------------------------------------------ plan
    def _unique_with(self, photo: Photo, remaining: Sequence[int]) -> bool:
        """Whether CRC uniquely determines the given still-missing bytes.

        Values are irrelevant for rank; the true completion always exists,
        so only the number of unknown bits and the matrix rank matter.
        """
        if not remaining:
            return True
        if len(remaining) > 4:
            return False
        local = [p - photo.data_offset for p in remaining]
        cols = crcsolve.bit_columns(photo.size, local)
        rank = 0
        basis = [0] * 32
        for _pos, _bit, col in cols:
            x = col
            while x:
                pivot = x.bit_length() - 1
                if basis[pivot]:
                    x ^= basis[pivot]
                else:
                    basis[pivot] = x
                    rank += 1
                    break
        return rank == 8 * len(remaining)

    def plan(self) -> List[int]:
        """Minimum set of block numbers that makes every photo restorable.

        Returns [] when no retransmission is needed.  Infeasible gap
        annotations (a photo already has no CRC-consistent completion) are
        reported by `plan_feasible()`; in that case the subset search below
        naturally finds nothing and returns [].
        """
        with self.lock:
            gap_blocks = sorted({block_of(p) for p in self.gaps if p not in self.filled})
            if not gap_blocks:
                return []
            if len(gap_blocks) > 20:  # defensive; protocol caps at 12
                raise SessionError("缺口块过多，无法规划", "too_many_blocks")
            per_photo: List[Tuple[Photo, List[int]]] = []
            for photo in self.parsed.photos:
                unfilled = [p for p in self.gaps_of(photo) if p not in self.filled]
                per_photo.append((photo, unfilled))
            n = len(gap_blocks)
            best: Optional[List[int]] = None
            for mask in range(1 << n):
                selected = {gap_blocks[i] for i in range(n) if (mask >> i) & 1}
                if best is not None and len(selected) >= len(best):
                    continue
                ok = True
                for photo, unfilled in per_photo:
                    remaining = [p for p in unfilled if block_of(p) not in selected]
                    if not self._unique_with(photo, remaining):
                        ok = False
                        break
                if ok:
                    cand = sorted(selected)
                    if best is None or (len(cand), cand) < (len(best), best):
                        best = cand
            return best or []

    def plan_feasible(self) -> bool:
        """False when the current annotation can never be fully restored."""
        with self.lock:
            for state in self.states():
                if state.status == STATUS_INCONSISTENT:
                    return False
            return True

    # ------------------------------------------------------------- submission
    def submit_block(self, number: int, body: bytes) -> dict:
        with self.lock:
            if not isinstance(number, int) or number < 0 or number >= self.total_blocks:
                raise SessionError(
                    f"块号 {number} 超出范围 0..{self.total_blocks - 1}",
                    "bad_block_number",
                )
            start = number * BLOCK
            end = min(start + BLOCK, self.length)
            expected = end - start
            if len(body) != expected:
                raise SessionError(
                    f"块 {number} 应为 {expected} 字节，实收 {len(body)} 字节",
                    "bad_block_length",
                )

            # Conflict check against everything already known.
            for i, value in enumerate(body):
                pos = start + i
                if pos in self.gaps:
                    if pos in self.filled and self.work[pos] != value:
                        return self._reject(number, pos,
                                            "与已补齐字节冲突", "conflict")
                elif self.work[pos] != value:
                    return self._reject(number, pos,
                                        "与实收内容冲突", "conflict")

            # Apply to a copy; commit only if every photo stays solvable.
            cand_work = bytearray(self.work)
            cand_filled = set(self.filled)
            for i, value in enumerate(body):
                pos = start + i
                if pos in self.gaps:
                    cand_work[pos] = value
                    cand_filled.add(pos)

            before = self.states()
            after = self.states(cand_work, cand_filled)
            for old, new in zip(before, after):
                if old.status == STATUS_INCONSISTENT:
                    continue
                if new.status == STATUS_INCONSISTENT:
                    return self._reject(
                        number, None,
                        f"会使 {old.photo.name} 无法还原（CRC 校验将失败）",
                        "would_break_photo",
                    )
                if old.status in (STATUS_RESTORABLE, STATUS_COMPLETE) and \
                        new.status not in (STATUS_RESTORABLE, STATUS_COMPLETE):
                    return self._reject(
                        number, None,
                        f"会使 {old.photo.name} 失去唯一解",
                        "would_break_photo",
                    )

            self.work = cand_work
            self.filled = cand_filled
            self.accepted_blocks.add(number)
            gap_before = len(self.gaps - self.filled)
            self.events.append({
                "ts": time.time(),
                "type": "block_accepted",
                "block": number,
                "remaining_missing_bytes": gap_before,
            })
            return {
                "ok": True,
                "accepted": True,
                "block": number,
                "message": f"块 {number} 已接收",
                "status": self.manifest(),
            }

    def _reject(self, number: int, pos: Optional[int], message: str, code: str) -> dict:
        detail = message if pos is None else f"{message}（偏移 {pos}）"
        self.events.append({
            "ts": time.time(),
            "type": "block_rejected",
            "block": number,
            "offset": pos,
            "reason": detail,
        })
        return {
            "ok": False,
            "accepted": False,
            "block": number,
            "code": code,
            "message": detail,
            "status": self.manifest(),
        }

    # ---------------------------------------------------------------- output
    def photo_bytes(self, index: int) -> Tuple[str, bytes]:
        with self.lock:
            if index < 0 or index >= len(self.parsed.photos):
                raise SessionError("照片编号不存在", "not_found", 404)
            state = self.states()[index]
            if not state.downloadable or state.recovered is None:
                raise SessionError(
                    f"照片 {state.photo.name} 尚未唯一还原（还缺 "
                    f"{len(state.unfilled)} 字节），不能下载",
                    "not_restorable",
                    409,
                )
            return state.photo.name, state.recovered

    def manifest(self) -> dict:
        with self.lock:
            states = self.states()
            plan = self.plan()
            feasible = not any(s.status == STATUS_INCONSISTENT for s in states)
            gaps = sorted(self.gaps)
            return {
                "ok": True,
                "session_id": self.id,
                "archive": {
                    "length": self.length,
                    "block_size": BLOCK,
                    "total_blocks": self.total_blocks,
                    "photos": len(self.parsed.photos),
                    "section": "single-volume ZIP32, stored, unencrypted",
                },
                "gaps": {
                    "count": len(gaps),
                    "blocks": sorted({block_of(p) for p in gaps}),
                    "missing_bytes": len(self.gaps - self.filled),
                    "ranges": positions_to_ranges(self.gaps),
                    "unfilled_ranges": positions_to_ranges(self.gaps - self.filled),
                },
                "photos": [s.as_dict(self.id) for s in states],
                "retransmit_plan": {
                    "blocks": plan,
                    "count": len(plan),
                    "feasible": feasible,
                    "note": (
                        "补发这些块后，所有照片都能唯一还原；数量已最小化。"
                        if feasible
                        else "当前标注无法通过补块还原全部照片（存在无解照片）。"
                    ),
                },
                "received_blocks": sorted(self.accepted_blocks),
                "rejected_blocks": [
                    e for e in self.events if e["type"] == "block_rejected"
                ],
                "events": self.events[-50:],
            }


class SessionStore:
    def __init__(self) -> None:
        self._sessions: Dict[str, Session] = {}
        self._lock = threading.RLock()

    def add(self, session: Session) -> Session:
        with self._lock:
            self._sessions[session.id] = session
        return session

    def get(self, sid: str) -> Session:
        with self._lock:
            s = self._sessions.get(sid)
        if s is None:
            raise SessionError("会话不存在", "not_found", 404)
        return s

    def count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def ids(self) -> list:
        with self._lock:
            return list(self._sessions)
