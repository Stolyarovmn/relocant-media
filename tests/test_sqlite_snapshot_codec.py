import hashlib
import json
from pathlib import Path

import pytest

from relocant_media.ops import actions_runtime
from relocant_media.ops.sqlite_backup_cli import create_snapshot
from relocant_media.ops.sqlite_restore import restore
from relocant_media.ops.sqlite_snapshot_codec import PACKED_ENCODING, packed_manifest
from relocant_media.ops.ssh_state_client import SSHStateClient
from relocant_media.storage.sqlite_schema import initialize_sqlite


class SnapshotStorage(SSHStateClient):
    def __init__(self) -> None:
        self.packed_snapshots = True
        self.blobs: dict[str, bytes] = {}

    def upload(self, path: Path, folder: str) -> str:
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        self.blobs[digest] = data
        return digest

    def download(self, file_id: str) -> bytes:
        return self.blobs[file_id]


def test_snapshot_crossing_legacy_limit_is_packed_and_restored(tmp_path, monkeypatch):
    source = tmp_path / "original.sqlite3"
    initialize_sqlite(source)
    save = tmp_path / "save"
    manifest = create_snapshot(source, save)
    previous = {**manifest, "drive_file_id": manifest["sha256"]}
    snapshot = save / "editorial.sqlite3"
    storage = SnapshotStorage()
    monkeypatch.setattr(actions_runtime, "MAX_BYTES", 100 * 1024)
    monkeypatch.setattr(actions_runtime, "SNAPSHOT_GROWTH_RESERVE", 10 * 1024)
    assert manifest["bytes"] > 90 * 1024
    with pytest.raises(actions_runtime.SnapshotCapacityError):
        actions_runtime.require_snapshot_capacity(snapshot)
    actions_runtime.check_snapshot_capacity(storage, previous, snapshot)
    updated, written = actions_runtime.upload_editorial_snapshot(
        storage, snapshot, "ssh_blobs", manifest, previous,
    )
    assert written and updated["storage_encoding"] == PACKED_ENCODING
    assert updated["sqlite_sha256"] == manifest["sha256"]
    assert updated["sha256"] == updated["drive_file_id"]
    assert updated["bytes"] < 90 * 1024
    work = tmp_path / "restore"
    work.mkdir()
    restored = actions_runtime.restored(storage, updated, work)
    assert restored.read_bytes() == snapshot.read_bytes()
    actions_runtime.check_snapshot_capacity(storage, updated, restored)
    reused, written = actions_runtime.upload_editorial_snapshot(
        storage, snapshot, "ssh_blobs", manifest, updated,
    )
    assert not written and reused == updated and len(storage.blobs) == 1


@pytest.mark.parametrize(("field", "value"), [("sqlite_bytes", 4096), ("sqlite_sha256", "f" * 64)])
def test_restore_rejects_wrong_uncompressed_identity(tmp_path, field, value):
    database = tmp_path / "original.sqlite3"
    initialize_sqlite(database)
    save = tmp_path / "save"
    manifest = create_snapshot(database, save)
    source, compressed = packed_manifest(save / "editorial.sqlite3", manifest)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({**compressed, field: value}))
    with pytest.raises(ValueError, match="decoded SQLite snapshot differs"):
        restore(source, manifest_path, tmp_path / "restore")
