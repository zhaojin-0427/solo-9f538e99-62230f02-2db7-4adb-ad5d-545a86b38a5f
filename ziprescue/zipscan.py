"""Strict single-volume ZIP32 scanner.

Only what the observatory link actually sends is accepted: method 0
(stored), no encryption, no ZIP64, one disk.  Everything else gets a
machine-readable error code and a human explanation, so the web process can
report the reason and keep receiving.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional

LOCAL_SIG = b"PK\x03\x04"
CENTRAL_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"
ZIP64_LOCATOR_SIG = b"PK\x06\x07"

# Error codes used by both the CLI and the HTTP layer.
E_EMPTY = "empty_archive"
E_BAD_SIGNATURE = "bad_header_signature"
E_TRUNCATED = "truncated_archive"
E_LENGTH_OOB = "length_out_of_bounds"
E_UNSUPPORTED = "unsupported_zip_feature"
E_CD_MISMATCH = "header_mismatch"
E_OVERLAP = "overlapping_entries"
E_BAD_GAPS = "invalid_gap_annotation"
E_TRAILING = "trailing_garbage"

ERROR_TEXT = {
    E_EMPTY: "文件为空，没有可解析的 ZIP32 结构。",
    E_BAD_SIGNATURE: "文件头签名错误：期望本地头 PK\\x03\\x04 或中央目录签名，实际不匹配。",
    E_TRUNCATED: "包被截断：缺少完整的中央目录/结尾记录，或数据在声明长度之前结束。",
    E_LENGTH_OOB: "长度越界：名字/扩展字段/正文长度指到了包尾之外。",
    E_UNSUPPORTED: "不支持的 ZIP 特性：仅接受单卷、未加密、未压缩（stored）的 ZIP32。",
    E_CD_MISMATCH: "本地头与中央目录不一致（名字、CRC、长度或方法）。",
    E_OVERLAP: "条目正文区间重叠，包结构不可信。",
    E_BAD_GAPS: "缺失字节标注无效：缺口必须完整落在照片正文内且互不重叠。",
    E_TRAILING: "结尾记录之后还有多余字节，包结构无法解释。",
}


class ZipError(Exception):
    def __init__(self, code: str, detail: str = "", offset: Optional[int] = None):
        self.code = code
        self.detail = detail
        self.offset = offset
        text = ERROR_TEXT.get(code, "未知错误")
        msg = f"{text}"
        if detail:
            msg += f"（{detail}）"
        if offset is not None:
            msg += f" [offset={offset}]"
        super().__init__(msg)
        self.message = msg

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
            "offset": self.offset,
        }


@dataclass
class Photo:
    index: int
    name: str
    header_offset: int
    data_offset: int
    size: int
    crc: int
    method: int
    flags: int
    disk_start: int = 0

    @property
    def data_end(self) -> int:
        return self.data_offset + self.size

    def payload_slice(self, data: bytes) -> bytes:
        return data[self.data_offset:self.data_end]

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "name": self.name,
            "header_offset": self.header_offset,
            "data_offset": self.data_offset,
            "size": self.size,
            "crc32": f"{self.crc:08x}",
            "method": self.method,
            "flags": self.flags,
            "data_end": self.data_end,
        }


@dataclass
class ParsedZip:
    photos: List[Photo]
    eocd_offset: int
    cd_offset: int
    cd_size: int
    comment: bytes = b""
    warnings: List[str] = field(default_factory=list)
    length: int = 0

    def as_dict(self) -> dict:
        return {
            "photos": [p.as_dict() for p in self.photos],
            "eocd_offset": self.eocd_offset,
            "central_directory_offset": self.cd_offset,
            "central_directory_size": self.cd_size,
            "warnings": list(self.warnings),
        }


def _u16(data: bytes, off: int) -> int:
    return struct.unpack_from("<H", data, off)[0]


def _u32(data: bytes, off: int) -> int:
    return struct.unpack_from("<I", data, off)[0]


def find_eocd(data: bytes) -> Optional[int]:
    """Return the offset of the last plausible end-of-central-directory."""
    if len(data) < 22:
        return None
    start = max(0, len(data) - 22 - 0xFFFF)
    # Scan backwards for the signature.
    pos = data.rfind(EOCD_SIG, start)
    while pos >= 0:
        if pos + 22 <= len(data):
            cd_size = _u32(data, pos + 12)
            cd_offset = _u32(data, pos + 16)
            comment_len = _u16(data, pos + 20)
            fits = cd_offset + cd_size <= pos and pos + 22 + comment_len <= len(data)
            if fits:
                return pos
            # A truncated/comment-less record may still be the right one.
        pos = data.rfind(EOCD_SIG, start, pos)
    return None


def _parse_empty(data: bytes) -> Optional[ParsedZip]:
    if len(data) < 22 or data[:4] != EOCD_SIG:
        return None
    entries = _u16(data, 10)
    cd_size = _u32(data, 12)
    cd_offset = _u32(data, 16)
    comment_len = _u16(data, 20)
    if entries != 0 or cd_size != 0 or cd_offset != 0:
        return None
    if 22 + comment_len != len(data):
        return None
    return ParsedZip(
        photos=[], eocd_offset=0, cd_offset=0, cd_size=0,
        comment=data[22:22 + comment_len], length=len(data),
    )


def scan_zip(data: bytes) -> ParsedZip:
    """Parse and validate a single-volume ZIP32 archive.

    Raises ZipError with a stable code on any structural problem.
    """
    if not data:
        raise ZipError(E_EMPTY, "0 字节")

    if data[:4] == EOCD_SIG and len(data) >= 22:
        # An empty single-volume archive is legal: just the EOCD record.
        parsed = _parse_empty(data)
        if parsed is not None:
            return parsed

    if data[:4] != LOCAL_SIG:
        # Distinguish a truncated archive (starts correctly but dies later)
        # from a wrong signature on the very first header.
        raise ZipError(
            E_BAD_SIGNATURE,
            f"包首 4 字节为 {data[:4].hex()}，不是本地头签名 504b0304",
            0,
        )

    eocd = find_eocd(data)
    if eocd is None:
        # No usable EOCD: the archive was cut short.
        raise ZipError(E_TRUNCATED, "找不到结尾记录 PK\\x05\\x06", len(data))

    disk_no = _u16(data, eocd + 4)
    cd_disk = _u16(data, eocd + 6)
    entries_disk = _u16(data, eocd + 8)
    entries_total = _u16(data, eocd + 10)
    cd_size = _u32(data, eocd + 12)
    cd_offset = _u32(data, eocd + 16)
    comment_len = _u16(data, eocd + 20)

    if disk_no != 0 or cd_disk != 0 or entries_disk != entries_total:
        raise ZipError(E_UNSUPPORTED, "分卷或跨盘 ZIP 不支持", eocd)
    if entries_total == 0xFFFF or cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        raise ZipError(E_UNSUPPORTED, "检测到 ZIP64 标记，仅支持 ZIP32", eocd)
    if cd_offset + cd_size > eocd:
        raise ZipError(
            E_LENGTH_OOB,
            f"中央目录 {cd_offset}+{cd_size} 越过结尾记录 {eocd}",
            eocd,
        )
    if eocd + 22 + comment_len > len(data):
        raise ZipError(E_TRUNCATED, "结尾记录注释区被截断", eocd)

    photos: List[Photo] = []
    warnings: List[str] = []
    pos = cd_offset
    prev_end = 0
    for i in range(entries_total):
        if pos + 46 > eocd:
            raise ZipError(E_TRUNCATED, f"中央目录第 {i} 条被截断", pos)
        if data[pos:pos + 4] != CENTRAL_SIG:
            raise ZipError(
                E_BAD_SIGNATURE,
                f"中央目录第 {i} 条签名不是 PK\\x01\\x02",
                pos,
            )
        flags = _u16(data, pos + 8)
        method = _u16(data, pos + 10)
        crc = _u32(data, pos + 16)
        comp_size = _u32(data, pos + 20)
        uncomp_size = _u32(data, pos + 24)
        name_len = _u16(data, pos + 28)
        extra_len = _u16(data, pos + 30)
        comment2_len = _u16(data, pos + 32)
        disk_start = _u16(data, pos + 34)
        local_offset = _u32(data, pos + 42)
        rec_end = pos + 46 + name_len + extra_len + comment2_len
        if rec_end > eocd:
            raise ZipError(E_TRUNCATED, f"中央目录条目 {i} 越界", pos)
        name_bytes = data[pos + 46:pos + 46 + name_len]
        extra = data[pos + 46 + name_len:pos + 46 + name_len + extra_len]
        pos = rec_end

        if disk_start != 0:
            raise ZipError(E_UNSUPPORTED, "条目位于其他分卷", local_offset)
        if flags & 0x1:
            raise ZipError(E_UNSUPPORTED, "条目已加密", local_offset)
        if method != 0:
            raise ZipError(
                E_UNSUPPORTED, f"压缩方法 {method}，仅接受 stored(0)", local_offset
            )
        if comp_size != uncomp_size:
            raise ZipError(
                E_LENGTH_OOB,
                f"stored 条目压缩长度 {comp_size} != 原始长度 {uncomp_size}",
                local_offset,
            )
        if any(extra[k:k + 2] == b"\x01\x00" for k in range(0, max(0, len(extra) - 1), 4)):
            # ZIP64 extended-information extra field.
            if 0xFFFFFFFF in (comp_size, uncomp_size, local_offset):
                raise ZipError(E_UNSUPPORTED, "ZIP64 扩展字段不支持", local_offset)

        if local_offset + 30 > len(data):
            raise ZipError(E_LENGTH_OOB, f"本地头偏移 {local_offset} 越界", local_offset)
        if data[local_offset:local_offset + 4] != LOCAL_SIG:
            raise ZipError(
                E_BAD_SIGNATURE,
                f"偏移 {local_offset} 处不是本地头 PK\\x03\\x04",
                local_offset,
            )
        l_flags = _u16(data, local_offset + 6)
        l_method = _u16(data, local_offset + 8)
        l_crc = _u32(data, local_offset + 14)
        l_comp = _u32(data, local_offset + 18)
        l_uncomp = _u32(data, local_offset + 22)
        l_name_len = _u16(data, local_offset + 26)
        l_extra_len = _u16(data, local_offset + 28)
        data_offset = local_offset + 30 + l_name_len + l_extra_len
        if data_offset > len(data):
            raise ZipError(
                E_LENGTH_OOB,
                f"正文起点 {data_offset} 越过包尾 {len(data)}",
                local_offset,
            )
        if data_offset + comp_size > len(data):
            raise ZipError(
                E_LENGTH_OOB,
                f"正文 {data_offset}+{comp_size} 越过包尾 {len(data)}",
                local_offset,
            )
        if data_offset + comp_size > cd_offset:
            raise ZipError(
                E_LENGTH_OOB,
                f"正文结束 {data_offset + comp_size} 越过中央目录起点 {cd_offset}",
                local_offset,
            )
        l_name = data[local_offset + 30:local_offset + 30 + l_name_len]
        if (l_flags & 0x1) or l_method != 0:
            raise ZipError(E_UNSUPPORTED, "本地头声明加密或非 stored", local_offset)
        if l_name != name_bytes:
            raise ZipError(E_CD_MISMATCH, f"条目 {i} 本地头与中央目录名字不同", local_offset)
        # Bit 3 means sizes/CRC follow the data; local values are placeholders.
        if not (flags & 0x8):
            if l_crc != crc or l_comp != comp_size or l_uncomp != uncomp_size:
                raise ZipError(
                    E_CD_MISMATCH,
                    f"条目 {i} 本地头 CRC/长度与中央目录不一致",
                    local_offset,
                )
        if name_len == 0:
            raise ZipError(E_BAD_SIGNATURE, f"条目 {i} 名字为空", local_offset)
        if b"\\x00" in name_bytes:
            raise ZipError(E_BAD_SIGNATURE, f"条目 {i} 名字含 NUL", local_offset)

        photo = Photo(
            index=i,
            name=name_bytes.decode("utf-8", "replace"),
            header_offset=local_offset,
            data_offset=data_offset,
            size=comp_size,
            crc=crc,
            method=method,
            flags=flags,
        )
        photos.append(photo)

    # Payloads must not overlap.  Central-directory order need not match
    # local-header order, so check after collecting all intervals.
    spans = sorted((p.header_offset, p.data_end, p.name) for p in photos)
    for i in range(1, len(spans)):
        if spans[i][0] < spans[i - 1][1]:
            raise ZipError(
                E_OVERLAP,
                f"条目 {i} 本地头 {spans[i][0]} 落在上一正文内（结束 {spans[i - 1][1]}）",
                spans[i][0],
            )
    prev_end = max((p.data_end for p in photos), default=0)

    if pos != cd_offset + cd_size:
        warnings.append(
            f"中央目录实际结束于 {pos}，记录声明 {cd_offset + cd_size}；按实际条目解析。"
        )
    if prev_end > cd_offset:
        raise ZipError(E_OVERLAP, "条目正文与中央目录重叠", prev_end)
    if eocd + 22 + comment_len < len(data):
        raise ZipError(
            E_TRAILING,
            f"结尾记录后仍有 {len(data) - (eocd + 22 + comment_len)} 字节无法解释",
            eocd,
        )

    return ParsedZip(
        photos=photos,
        eocd_offset=eocd,
        cd_offset=cd_offset,
        cd_size=cd_size,
        comment=data[eocd + 22:eocd + 22 + comment_len],
        warnings=warnings,
        length=len(data),
    )
