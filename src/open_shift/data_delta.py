"""Small, self-contained binary deltas for GameMaker ``data.win`` files.

The player package cannot include UTMT or a second copy of ``data.win``. A
delta stores content-defined spans: spans identical to the build input
are references into that file; changed spans are zlib-compressed in the
delta. Content-defined boundaries survive inserted or removed bytes before an
unchanged region.
"""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
import zlib
from pathlib import Path

from .game_data import GameDataError, _read_chunks


class DataDeltaError(ValueError):
    """Raised when a delta is invalid, unsafe, or inefficient."""


_MAGIC = b"OSDELTA3"
_VERSION = 3
_HEADER = struct.Struct("<8sIQQI")
_LEGACY_HEADER = struct.Struct("<8sIQQ32s32sI")
_CHUNK = struct.Struct("<4sI")
_CHUNK_COUNT = struct.Struct("<I")
# opcode, source offset, uncompressed output size, payload size. A COPY
# record has no payload; a DATA record contains zlib bytes or a literal.
_RECORD = struct.Struct("<B7xQQQ")
_COPY = 0
_DATA = 1
_LITERAL = 2
_MAX_CHUNKS = 100_000
_MIN_CHUNK = 16 * 1024
_MAX_CHUNK = 256 * 1024
_MASK = (1 << 16) - 1
_U64_MASK = (1 << 64) - 1
_HASH_WINDOW = 64
_HASH_BASE = 0x9E3779B185EBCA87
_HASH_POWER = pow(_HASH_BASE, _HASH_WINDOW - 1, 1 << 64)


def _sha256(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


def _parse(path: Path) -> bytes:
    raw = path.read_bytes()
    try:
        _read_chunks(raw)
    except (GameDataError, ValueError) as exc:
        raise DataDeltaError(f"{path} was not a valid FORM data.win: {exc}") from exc
    return raw


def _layout(data: bytes | bytearray) -> bytes:
    """Record chunk boundaries, never a fingerprint of the player's file."""
    chunks = _read_chunks(data)
    return _CHUNK_COUNT.pack(len(chunks)) + b"".join(
        _CHUNK.pack(chunk.name.encode("ascii"), chunk.size) for chunk in chunks
    )


def _content_spans(data: bytes) -> list[tuple[int, int]]:
    """Return deterministic content-defined spans for a byte sequence."""

    if not data:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    rolling = 0
    for offset, byte in enumerate(data):
        # A rolling polynomial hash is independent of the previous chunk
        # boundary. This is what lets a shifted region rejoin the baseline.
        if offset < _HASH_WINDOW:
            rolling = (rolling * _HASH_BASE + byte) & _U64_MASK
        else:
            rolling = (
                (rolling - data[offset - _HASH_WINDOW] * _HASH_POWER) * _HASH_BASE + byte
            ) & _U64_MASK
        length = offset + 1 - start
        if length < _MIN_CHUNK:
            continue
        if (rolling & _MASK) == 0 or length >= _MAX_CHUNK:
            spans.append((start, offset + 1))
            start = offset + 1
    if start < len(data):
        spans.append((start, len(data)))
    return spans


def _chunk_key(payload: bytes) -> bytes:
    return hashlib.sha256(payload).digest()


def create_delta(
    original_data_win: str | Path,
    patched_data_win: str | Path,
    output: str | Path,
    *,
    max_ratio: float = 0.80,
) -> dict[str, object]:
    """Create a content-defined delta and reject a near-full result."""

    original_path = Path(original_data_win).expanduser().resolve()
    patched_path = Path(patched_data_win).expanduser().resolve()
    output_path = Path(output).expanduser().resolve()
    if not original_path.is_file() or not patched_path.is_file():
        raise DataDeltaError("original and patched data.win files must exist")
    if output_path in (original_path, patched_path):
        raise DataDeltaError("delta output must be separate from the input files")
    original = _parse(original_path)
    patched = _parse(patched_path)
    original_spans = _content_spans(original)
    patched_spans = _content_spans(patched)
    original_by_key: dict[bytes, list[tuple[int, int]]] = {}
    for start, end in original_spans:
        original_by_key.setdefault(_chunk_key(original[start:end]), []).append((start, end))

    records: list[tuple[int, int, int, bytes]] = []
    embedded_bytes = 0
    copy_count = 0
    for start, end in patched_spans:
        payload = patched[start:end]
        match = None
        for source_start, source_end in original_by_key.get(_chunk_key(payload), ()):
            if original[source_start:source_end] == payload:
                match = (source_start, source_end)
                break
        if match is not None:
            records.append((_COPY, match[0], len(payload), b""))
            copy_count += 1
            continue
        compressed = zlib.compress(payload, level=9)
        encoding = _DATA
        if len(compressed) >= len(payload):
            compressed = payload
            encoding = _LITERAL
        records.append((encoding, 0, len(payload), compressed))
        embedded_bytes += len(compressed)

    if not records or len(records) > _MAX_CHUNKS:
        raise DataDeltaError("data.win content table was invalid or too large")
    layout = _layout(original) + _layout(patched)
    estimated = _HEADER.size + len(layout) + sum(_RECORD.size + len(data) for _, _, _, data in records)
    ratio = estimated / max(1, len(patched))
    if ratio >= max_ratio:
        raise DataDeltaError(
            f"delta would be too large ({estimated} bytes, {ratio:.1%} of patched data.win); "
            "refusing to ship a near-full-file patch"
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    original_hash = _sha256(original_path)
    patched_hash = _sha256(patched_path)
    with output_path.open("wb") as handle:
        handle.write(_HEADER.pack(_MAGIC, _VERSION, len(original), len(patched), len(records)))
        handle.write(layout)
        for encoding, source_offset, size, data in records:
            handle.write(_RECORD.pack(encoding, source_offset, size, len(data)))
            handle.write(data)
    return {
        "status": "created",
        "original_sha256": original_hash.hex(),
        "patched_sha256": patched_hash.hex(),
        "original_size": len(original),
        "patched_size": len(patched),
        "delta_size": output_path.stat().st_size,
        "ratio": ratio,
        "chunk_count": len(records),
        "copied_chunks": copy_count,
        "embedded_bytes": embedded_bytes,
    }


def apply_delta(
    original_data_win: str | Path,
    delta: str | Path,
    destination: str | Path,
) -> dict[str, object]:
    """Apply a verified delta atomically without modifying the source."""

    original_path = Path(original_data_win).expanduser().resolve()
    delta_path = Path(delta).expanduser().resolve()
    destination_path = Path(destination).expanduser().resolve()
    if not original_path.is_file() or not delta_path.is_file():
        raise DataDeltaError("original data.win and delta file must exist")
    if original_path == destination_path or delta_path == destination_path:
        raise DataDeltaError("delta output must be separate from the input files")
    original = _parse(original_path)
    with delta_path.open("rb") as handle:
        legacy = handle.read(8) == b"OSDELTA2"
        handle.seek(0)
        fmt = _LEGACY_HEADER if legacy else _HEADER
        header = handle.read(fmt.size)
        if len(header) != fmt.size:
            raise DataDeltaError("delta header was truncated")
        expected_layout = None
        if legacy:
            magic, version, original_size, patched_size, _, _, count = fmt.unpack(header)
            if version != 2:
                raise DataDeltaError("delta format was unsupported")
        else:
            magic, version, original_size, patched_size, count = fmt.unpack(header)
            if magic != _MAGIC or version != _VERSION:
                raise DataDeltaError("delta format was unsupported")
            source_layout = _layout(original)
            if handle.read(len(source_layout)) != source_layout:
                raise DataDeltaError("data.win chunk layout differs from the patch baseline")
            raw_count = handle.read(_CHUNK_COUNT.size)
            if len(raw_count) != _CHUNK_COUNT.size:
                raise DataDeltaError("delta layout was truncated")
            chunk_count = _CHUNK_COUNT.unpack(raw_count)[0]
            if not 1 <= chunk_count <= _MAX_CHUNKS:
                raise DataDeltaError("delta layout count was invalid")
            expected_layout = raw_count + handle.read(chunk_count * _CHUNK.size)
        if original_size != len(original):
            raise DataDeltaError("data.win size differs from the patch baseline")
        if count < 1 or count > _MAX_CHUNKS:
            raise DataDeltaError("delta content count was invalid")
        output = bytearray()
        for _ in range(count):
            raw_record = handle.read(_RECORD.size)
            if len(raw_record) != _RECORD.size:
                raise DataDeltaError("delta record was truncated")
            encoding, source_offset, size, data_size = _RECORD.unpack(raw_record)
            if size == 0 or data_size > patched_size or len(output) + size > patched_size:
                raise DataDeltaError("delta record size was invalid")
            if encoding == _COPY:
                if data_size != 0 or source_offset + size > len(original):
                    raise DataDeltaError("delta referenced an invalid original span")
                payload = original[source_offset : source_offset + size]
            elif encoding in (_DATA, _LITERAL):
                data = handle.read(data_size)
                if len(data) != data_size:
                    raise DataDeltaError("delta payload was truncated")
                if encoding == _DATA:
                    try:
                        payload = zlib.decompress(data)
                    except zlib.error as exc:
                        raise DataDeltaError("delta compressed payload was invalid") from exc
                else:
                    payload = data
            else:
                raise DataDeltaError("delta payload encoding was unsupported")
            if len(payload) != size:
                raise DataDeltaError("delta payload size did not match its record")
            output.extend(payload)
        if handle.read(1):
            raise DataDeltaError("delta contained trailing bytes")
    if len(output) != patched_size:
        raise DataDeltaError("delta reconstructed an unexpected data.win size")
    try:
        output_layout = _layout(output)
    except GameDataError as exc:
        raise DataDeltaError("reconstructed data.win was malformed") from exc
    if expected_layout is not None and output_layout != expected_layout:
        raise DataDeltaError("reconstructed data.win chunk layout was invalid")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination_path.name}.", suffix=".tmp", dir=destination_path.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        temporary.write_bytes(output)
        temporary.replace(destination_path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return {
        "status": "applied",
        "original_sha256": hashlib.sha256(original).hexdigest(),
        "patched_sha256": hashlib.sha256(output).hexdigest(),
        "destination": str(destination_path),
        "file_size": len(output),
    }
