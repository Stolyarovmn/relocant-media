"""Validate an immutable snapshot before restoring into a fresh local directory."""
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine

from relocant_media.ops.sqlite_snapshot_codec import PACKED_ENCODING, PACKED_LIMIT, unpack
from relocant_media.storage.sqlite_schema import SQLITE_SCHEMA_VERSION, verify_sqlite_schema


def restore(snapshot: Path, manifest_path: Path, output: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("kind") != "sqlite-backup"
        or manifest.get("upload_ready") is not True
        or manifest.get("schema_version") != SQLITE_SCHEMA_VERSION
        or not snapshot.is_file()
        or output.exists()
    ):
        raise ValueError("valid snapshot and new restore directory required")
    with snapshot.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if (
        digest != manifest.get("sha256")
        or snapshot.stat().st_size != manifest.get("bytes")
    ):
        raise ValueError("snapshot checksum/size mismatch")
    encoding = manifest.get("storage_encoding")
    if encoding not in (None, PACKED_ENCODING):
        raise ValueError("unsupported SQLite snapshot encoding")
    if encoding == PACKED_ENCODING and snapshot.stat().st_size > PACKED_LIMIT:
        raise ValueError("compressed snapshot exceeds transport bound")
    output.mkdir(parents=True, exist_ok=False)
    target = output / "editorial.sqlite3"
    with snapshot.open("rb") as source, target.open("xb") as destination:
        if encoding == PACKED_ENCODING:
            unpack(source, destination, expected_size=manifest.get("sqlite_bytes"),
                   expected_sha=manifest.get("sqlite_sha256"))
        else:
            shutil.copyfileobj(source, destination)
    with target.open("rb") as stream:
        raw_digest = manifest["sqlite_sha256"] if encoding == PACKED_ENCODING else digest
        if hashlib.file_digest(stream, "sha256").hexdigest() != raw_digest:
            raise ValueError("restored bytes differ")
    engine = create_engine(f"sqlite:///{target.resolve().as_posix()}")
    try:
        verify_sqlite_schema(engine)
    finally:
        engine.dispose()
    result = {"verified": True, "sha256": digest, "activated": False}
    with (output / "restore.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
    return result
