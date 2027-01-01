"""Write-ahead journal for the FAISS index (P0, ports-contract A10).

Every confirmed vector mutation is appended here and ``fsync``-ed before
the call returns, so a crash (kill -9 / power loss) never loses a write
the caller saw succeed.  The full index file is only rewritten at
checkpoint time (throttled by op count / journal bytes / age, plus
``close()``), which turns the old per-write O(n) full rewrite — O(n^2)
over n writes — into an O(record) append per write.

Record framing (append-only, torn-tail tolerant)::

    [4B big-endian payload length][payload][4B CRC32 of payload]
    payload = [1B op][8B generation][4B count][4B dim]
              [count x int64 ids][count x dim float32 vectors (add only)]

Replay stops at the first incomplete or CRC-mismatched record: that can
only be the tail of a write that never returned success, so dropping it
preserves the confirmed-write guarantee.  Records are idempotent by
memory id (add replaces, remove of an absent id is a no-op), so
replaying a journal that was already checkpointed is harmless.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass

OP_ADD = 1
OP_REMOVE = 2

_HEADER = struct.Struct(">BqII")  # op, generation, count, dim
_FRAME = struct.Struct(">I")  # payload length / crc32
#: Sanity bound so a corrupt length prefix cannot trigger a huge read.
MAX_PAYLOAD_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class JournalRecord:
    op: int
    generation: int
    ids: tuple[int, ...]
    dim: int
    vectors: bytes = b""  # count*dim little-endian float32, add only


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path or ".", os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class VectorJournal:
    """Append-only mutation journal living next to the index files."""

    def __init__(self, path: str) -> None:
        self._path = str(path)

    @property
    def path(self) -> str:
        return self._path

    def size(self) -> int:
        try:
            return os.path.getsize(self._path)
        except OSError:
            return 0

    def append_add(self, generation: int, ids, vectors) -> int:
        """Append an add/replace record; returns journal size after fsync.

        ``vectors`` is a contiguous float32 array-like with ``tobytes()``
        (numpy) or raw bytes of ``len(ids) * dim * 4``.
        """
        ids = [int(i) for i in ids]
        raw = vectors.tobytes() if hasattr(vectors, "tobytes") else bytes(vectors)
        dim = len(raw) // (4 * len(ids)) if ids else 0
        return self._append(OP_ADD, generation, ids, dim, raw)

    def append_remove(self, generation: int, ids) -> int:
        return self._append(OP_REMOVE, generation, [int(i) for i in ids], 0, b"")

    def _append(
        self, op: int, generation: int, ids: list[int], dim: int, raw: bytes
    ) -> int:
        payload = (
            _HEADER.pack(op, int(generation), len(ids), int(dim))
            + struct.pack(f"<{len(ids)}q", *ids)
            + raw
        )
        frame = _FRAME.pack(len(payload)) + payload
        frame += _FRAME.pack(zlib.crc32(payload) & 0xFFFFFFFF)
        dirname = os.path.dirname(self._path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        existed = os.path.exists(self._path)
        with open(self._path, "ab") as fh:
            fh.write(frame)
            fh.flush()
            os.fsync(fh.fileno())
        if not existed:
            _fsync_dir(dirname)
        return self.size()

    def replay(self) -> tuple[list[JournalRecord], int, int]:
        """Return ``(records, good_bytes, total_bytes)``.

        Stops at the first torn/corrupt record; ``good_bytes`` is the
        offset just past the last intact record.
        """
        try:
            with open(self._path, "rb") as fh:
                data = fh.read()
        except OSError:
            return [], 0, 0
        records: list[JournalRecord] = []
        offset = 0
        total = len(data)
        while offset + _FRAME.size <= total:
            (length,) = _FRAME.unpack_from(data, offset)
            end = offset + _FRAME.size + length + _FRAME.size
            if length > MAX_PAYLOAD_BYTES or end > total:
                break  # torn tail: write never confirmed
            payload = data[offset + _FRAME.size : offset + _FRAME.size + length]
            (crc,) = _FRAME.unpack_from(data, offset + _FRAME.size + length)
            if zlib.crc32(payload) & 0xFFFFFFFF != crc:
                break
            record = self._decode(payload)
            if record is None:
                break
            records.append(record)
            offset = end
        return records, offset, total

    @staticmethod
    def _decode(payload: bytes) -> JournalRecord | None:
        if len(payload) < _HEADER.size:
            return None
        op, generation, count, dim = _HEADER.unpack_from(payload)
        if op not in (OP_ADD, OP_REMOVE) or count < 0 or dim < 0:
            return None
        ids_end = _HEADER.size + count * 8
        if len(payload) < ids_end:
            return None
        ids = struct.unpack_from(f"<{count}q", payload, _HEADER.size)
        vectors = payload[ids_end:]
        if op == OP_ADD and len(vectors) != count * dim * 4:
            return None
        if op == OP_REMOVE and vectors:
            return None
        return JournalRecord(
            op=op, generation=generation, ids=tuple(ids), dim=dim, vectors=vectors
        )

    def truncate_to(self, size: int) -> None:
        """Drop a torn tail (or everything, with size=0) durably."""
        if not os.path.exists(self._path):
            return
        with open(self._path, "r+b") as fh:
            fh.truncate(size)
            fh.flush()
            os.fsync(fh.fileno())

    def clear(self) -> None:
        self.truncate_to(0)
