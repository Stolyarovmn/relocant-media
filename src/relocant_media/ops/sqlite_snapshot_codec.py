"""Bounded, lossless representation of an immutable SQLite snapshot."""

import gzip
import hashlib
import shutil
from pathlib import Path
from typing import Any, BinaryIO

PACKED_MAGIC = b"relocant-sqlite-gzip-v1\0"
PACKED_ENCODING = "gzip-v1"
MAX_SQLITE_BYTES = 1024 * 1024 * 1024
PACKED_LIMIT = 256 * 1024 * 1024
COPY_CHUNK = 1024 * 1024


def pack(source: Path, target: Path) -> None:
    if not 0 < source.stat().st_size <= MAX_SQLITE_BYTES:
        raise ValueError("SQLite snapshot exceeds logical size bound")
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        outgoing.write(PACKED_MAGIC)
        with gzip.GzipFile(filename="", mode="wb", fileobj=outgoing, mtime=0,
                           compresslevel=3) as archive:
            shutil.copyfileobj(incoming, archive, length=COPY_CHUNK)


def packed_manifest(source: Path, manifest: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    target = source.with_suffix(".sqlite3.gz")
    pack(source, target)
    size = target.stat().st_size
    if size > PACKED_LIMIT:
        raise ValueError("compressed snapshot exceeds transport bound")
    with target.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return target, {
        **manifest,
        "storage_encoding": PACKED_ENCODING,
        "sqlite_bytes": manifest["bytes"],
        "sqlite_sha256": manifest["sha256"],
        "file": target.name,
        "bytes": size,
        "sha256": digest,
    }


def unpack(
    source: BinaryIO, target: BinaryIO, *, expected_size: Any, expected_sha: Any,
) -> None:
    if (type(expected_size) is not int or not 0 < expected_size <= MAX_SQLITE_BYTES
            or source.read(len(PACKED_MAGIC)) != PACKED_MAGIC):
        raise ValueError("invalid compressed SQLite snapshot")
    digest = hashlib.sha256()
    remaining = expected_size
    with gzip.GzipFile(mode="rb", fileobj=source) as archive:
        while remaining:
            chunk = archive.read(min(COPY_CHUNK, remaining))
            if not chunk:
                raise ValueError("truncated SQLite snapshot")
            digest.update(chunk)
            target.write(chunk)
            remaining -= len(chunk)
        if archive.read(1) or digest.hexdigest() != expected_sha:
            raise ValueError("decoded SQLite snapshot differs from manifest")
