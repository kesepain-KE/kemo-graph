"""Bounded IO for the standard little-endian FAISS IDMap2(FlatIP) file.

Flat codes precede the ID array. Never pass untrusted length fields to the
native deserializer; check the installed writer's layout before staging.
"""

from __future__ import annotations

import hashlib
import os
import struct
from functools import lru_cache
from pathlib import Path

import numpy as np

from core.rag.errors import IndexIntegrityError

_HEADER = struct.Struct("<4siqqq?i")
_LENGTH = struct.Struct("<Q")
_OFFSET = 2 * _HEADER.size + _LENGTH.size


def _header(d: int, n: int) -> bytes:
    def part(tag):
        return _HEADER.pack(tag, d, n, 1 << 20, 1 << 20, True, 0)

    return part(b"IxM2") + part(b"IxFI") + _LENGTH.pack(n * d)


@lru_cache(maxsize=1)
def _check_writer():
    import faiss

    probe = faiss.IndexIDMap2(faiss.IndexFlatIP(2))
    probe.add_with_ids(np.array([[1, 2]], "f"), np.array([7], "int64"))
    expected = _header(2, 1) + struct.pack("<ffQq", 1, 2, 1, 7)
    if bytes(faiss.serialize_index(probe)) != expected:
        raise IndexIntegrityError("此 FAISS 版本不支持分批写入 IxM2/IxFI")


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


class FlatFile:
    def __init__(self, path: Path, dimensions: int):
        self.path = path
        self.dimensions = dimensions
        self.stride = dimensions * 4

    def id_offset(self, count):
        return _OFFSET + self.stride * count + _LENGTH.size

    def count(self) -> int:
        with self.path.open("rb") as stream:
            header = stream.read(_OFFSET)
            if len(header) == _OFFSET:
                n = _HEADER.unpack_from(header)[2]
                if (
                    n >= 0
                    and self.path.stat().st_size == self.id_offset(n) + n * 8
                    and header == _header(self.dimensions, n)
                ):
                    stream.seek(self.id_offset(n) - _LENGTH.size)
                    if stream.read(_LENGTH.size) == _LENGTH.pack(n):
                        return n
        raise IndexIntegrityError(f"FAISS 类型、维度或长度不一致：{self.path}")

    def start(self, n):
        _check_writer()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("wb") as stream:
            stream.write(_header(self.dimensions, n))
            stream.seek(self.id_offset(n) - _LENGTH.size)
            stream.write(_LENGTH.pack(n))
            stream.flush()
            os.fsync(stream.fileno())

    def append(self, n, offset, ids, codes):
        if len(codes) != self.stride * len(ids) or offset + len(ids) > n:
            raise IndexIntegrityError("FAISS 分批写入长度不一致")
        with self.path.open("r+b") as stream:
            stream.seek(_OFFSET + self.stride * offset)
            stream.write(codes)
            stream.seek(self.id_offset(n) + offset * 8)
            stream.write(np.asarray(ids, dtype="<i8").tobytes())
            stream.flush()
            os.fsync(stream.fileno())

    def blocks(self, batch, *, ids_only=False):
        n = self.count()
        with self.path.open("rb") as stream:
            for offset in range(0, n, batch):
                size = min(batch, n - offset)
                stream.seek(self.id_offset(n) + offset * 8)
                ids = np.frombuffer(stream.read(size * 8), "<i8")
                codes = None
                if not ids_only:
                    stream.seek(_OFFSET + offset * self.stride)
                    codes = stream.read(size * self.stride)
                if len(ids) != size or (
                    codes is not None and len(codes) != size * self.stride
                ):
                    raise IndexIntegrityError("FAISS 分批读取长度不一致")
                yield ids, codes
