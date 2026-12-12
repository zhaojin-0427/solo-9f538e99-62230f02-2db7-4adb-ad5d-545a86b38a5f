"""CRC32 linear algebra for reconstructing zero-filled (missed) bytes.

For a fixed-length byte string, zlib.crc32 is an affine function of the
input bits.  Therefore, if we know every byte except a small set of
"missing" positions (zero-filled on receipt), the difference between the
target CRC and the CRC of the zero-filled buffer is a linear function of
the missing bits.  Solving that 32-equation GF(2) system tells us either

  * the missing bytes are uniquely determined (rank == number of bits), or
  * there are several candidates (rank < number of bits), or
  * no candidate exists (the known bytes contradict the CRC).

The implementation only uses the zlib polynomial through the standard
byte-at-a-time table, and applies the "one more zero byte" linear operator
by fast exponentiation, so it stays fast even for multi-megabyte photos.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Standard CRC-32 (reflected, poly 0xEDB88320) lookup table.
def _make_table() -> List[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ (0xEDB88320 if (c & 1) else 0)
        table.append(c)
    return table


TABLE = _make_table()


def _zero_step(crc: int) -> int:
    """Feed one zero byte into a raw CRC register (init 0, no final xor)."""
    return TABLE[crc & 0xFF] ^ (crc >> 8)


def _mat_apply(cols: Sequence[int], vec: int) -> int:
    """Apply a GF(2) matrix (list of 32 column masks) to a 32-bit vector."""
    out = 0
    i = 0
    while vec:
        if vec & 1:
            out ^= cols[i]
        vec >>= 1
        i += 1
    return out


def _mat_mul(a: Sequence[int], b: Sequence[int]) -> List[int]:
    """Matrix product a @ b (apply b first, then a)."""
    return [_mat_apply(a, col) for col in b]


class _ZeroShift:
    """Applies N zero byte-steps to a raw CRC register, fast."""

    def __init__(self, max_len: int):
        base = [_zero_step(1 << j) for j in range(32)]
        self._pow: List[List[int]] = [base]
        n = max(0, int(max_len).bit_length())
        for _ in range(1, n + 1):
            prev = self._pow[-1]
            self._pow.append(_mat_mul(prev, prev))

    def apply(self, vec: int, steps: int) -> int:
        k = 0
        while steps:
            if steps & 1:
                vec = _mat_apply(self._pow[k], vec)
            steps >>= 1
            k += 1
        return vec


# Cache one shift helper per photo length.
_SHIFTS: Dict[int, _ZeroShift] = {}


def _shift(length: int) -> _ZeroShift:
    s = _SHIFTS.get(length)
    if s is None:
        s = _ZeroShift(length)
        _SHIFTS[length] = s
    return s


def bit_columns(length: int, positions: Iterable[int]) -> List[Tuple[int, int, int]]:
    """Return (position, bit_index, column) for every bit of the given bytes.

    The column is the CRC32 difference caused by setting that bit (the other
    bits of the missing bytes are held at zero).
    """
    shifter = _shift(length)
    out: List[Tuple[int, int, int]] = []
    for pos in positions:
        if not 0 <= pos < length:
            raise ValueError("missing byte position out of range")
        steps = length - 1 - pos
        for bit in range(8):
            vec = shifter.apply(TABLE[1 << bit], steps)
            if vec:
                out.append((pos, bit, vec))
    return out


def _basis_reduce(columns: Sequence[Tuple[int, int, int]], target: int):
    """XOR-basis over GF(2)^32.  Returns (rank, consistent)."""
    basis = [0] * 32
    rank = 0
    for _pos, _bit, col in columns:
        x = col
        while x:
            pivot = x.bit_length() - 1
            if basis[pivot]:
                x ^= basis[pivot]
            else:
                basis[pivot] = x
                rank += 1
                break
    rem = target
    while rem:
        pivot = rem.bit_length() - 1
        if basis[pivot]:
            rem ^= basis[pivot]
        else:
            return rank, False
    return rank, True


def byte_rank(length: int, positions: Sequence[int]) -> int:
    """Rank of the full CRC map restricted to the given byte positions.

    Computed from at most the first eight bytes when those already span all
    32 bits; otherwise the remaining bytes are folded in.  Used to decide
    whether an affine CRC system has a solution without building a huge
    matrix for every byte.
    """
    basis = [0] * 32
    rank = 0
    for pos in positions:
        if rank == 32:
            break
        for _p, _b, col in bit_columns(length, [pos]):
            x = col
            while x:
                pivot = x.bit_length() - 1
                if basis[pivot]:
                    x ^= basis[pivot]
                else:
                    basis[pivot] = x
                    rank += 1
                    break
    return rank


def analyze(
    length: int,
    data_with_zeros: bytes,
    missing_positions: Iterable[int],
    target_crc: int,
    full: bool = True,
) -> Dict[str, object]:
    """Analyse the CRC system for one photo.

    Returns a dict with:
      consistent : bool   -- at least one completion exists
      rank       : int
      bits       : int    -- number of unknown bits (8 * missing bytes)
      unique     : bool   -- exactly one completion exists
      missing    : sorted list of missing byte positions

    With ``full=False`` and more than four missing bytes the expensive
    consistency test is skipped (only ``unique`` can be decided, and it is
    always False there).  The caller uses this for large gap sets where the
    true completion is guaranteed to exist while the annotation is intact.
    """
    missing = sorted(set(int(p) for p in missing_positions))
    for p in missing:
        if not 0 <= p < length:
            raise ValueError("missing byte position out of range")
    nbits = 8 * len(missing)
    if not missing:
        crc = _crc32(data_with_zeros)
        return {
            "consistent": crc == (target_crc & 0xFFFFFFFF),
            "rank": 0, "bits": 0,
            "unique": crc == (target_crc & 0xFFFFFFFF),
            "missing": [],
        }
    if nbits > 32:
        # More unknowns than equations: never unique.  Consistency needs the
        # target to lie in the column span; for a large gap set that span is
        # normally all of GF(2)^32, so a cheap rank probe settles it.
        if not full:
            return {"consistent": True, "rank": 32, "bits": nbits,
                    "unique": False, "missing": missing}
        rank = byte_rank(length, missing)
        if rank == 32:
            return {"consistent": True, "rank": 32, "bits": nbits,
                    "unique": False, "missing": missing}
        cols = bit_columns(length, missing)
        rank, consistent = _basis_reduce(cols, (target_crc ^ _crc32(data_with_zeros)) & 0xFFFFFFFF)
        return {"consistent": bool(consistent), "rank": rank, "bits": nbits,
                "unique": False, "missing": missing}
    cols = bit_columns(length, missing)
    rank, consistent = _basis_reduce(cols, (target_crc ^ _crc32(data_with_zeros)) & 0xFFFFFFFF)
    return {
        "consistent": bool(consistent),
        "rank": rank,
        "bits": nbits,
        "unique": bool(consistent and rank == nbits),
        "missing": missing,
    }


def _crc32(data) -> int:
    import zlib

    return zlib.crc32(data) & 0xFFFFFFFF


def solve(
    length: int,
    data_with_zeros: bytes,
    missing_positions: Iterable[int],
    target_crc: int,
) -> Optional[bytes]:
    """Return the unique completion, or None when it is not unique/solvable."""
    missing = sorted(set(int(p) for p in missing_positions))
    info = analyze(length, data_with_zeros, missing, target_crc)
    if not info["unique"]:
        return None
    nbits = 8 * len(missing)
    entries = bit_columns(length, missing)

    # Build one row per CRC output bit: coefficient mask over variables, rhs.
    rows: List[List[int]] = [[0, 0] for _ in range(32)]
    target = (target_crc ^ _crc32(data_with_zeros)) & 0xFFFFFFFF
    for var, (_pos, _bit, col) in enumerate(entries):
        mask = 1 << var
        while col:
            low = col & -col
            rows[low.bit_length() - 1][0] |= mask
            col ^= low
    for row in range(32):
        if (target >> row) & 1:
            rows[row][1] = 1

    # Gauss-Jordan elimination.
    pivot_row_of_var = [-1] * nbits
    r = 0
    for cvar in range(nbits):
        sel = -1
        for i in range(r, 32):
            if (rows[i][0] >> cvar) & 1:
                sel = i
                break
        if sel < 0:
            continue
        rows[r], rows[sel] = rows[sel], rows[r]
        for i in range(32):
            if i != r and ((rows[i][0] >> cvar) & 1):
                rows[i][0] ^= rows[r][0]
                rows[i][1] ^= rows[r][1]
        pivot_row_of_var[cvar] = r
        r += 1

    for i in range(32):
        if rows[i][0] == 0 and rows[i][1]:
            return None
    if r != nbits:
        return None

    values = [0] * nbits
    for cvar in range(nbits):
        row = pivot_row_of_var[cvar]
        if row >= 0:
            values[cvar] = rows[row][1]

    buf = bytearray(data_with_zeros)
    for var, (pos, bit, _col) in enumerate(entries):
        if values[var]:
            buf[pos] |= 1 << bit
    out = bytes(buf)
    if _crc32(out) != (target_crc & 0xFFFFFFFF):
        return None
    return out
