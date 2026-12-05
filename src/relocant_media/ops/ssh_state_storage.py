#!/usr/bin/env python3
"""Standalone storage-only SSH helper. No application, SQLite, AI or Telegram imports."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

MAX_HEADER = 1024 * 1024
MAX_STATE = 512 * 1024
MAX_BLOB = 256 * 1024 * 1024
CHUNK = 64 * 1024
HELPER_COMMAND = "/usr/local/libexec/relocant-media/ssh-state-storage"
TRUSTED_MARKER_UID = 0
CAPACITY_RESERVE = 16 * 1024 * 1024
CLAIM_HEADROOM = 2 * MAX_BLOB + CAPACITY_RESERVE
RETENTION_TTL = timedelta(hours=24)
RETENTION_RENEWAL_LEAD = timedelta(hours=8)
SNAPSHOT_RETENTION_DAYS = 7
PACKED_SNAPSHOT_MAGIC = b"relocant-sqlite-gzip-v1\0"
MAX_SQLITE_BYTES = 1024 * 1024 * 1024


class StorageError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def require(condition: bool, code: str = "invalid_request") -> None:
    if not condition:
        raise StorageError(code)


def hex_digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def encode(value: Any) -> bytes:
    content = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    require(len(content) <= MAX_STATE)
    return content


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def private_file(path: Path) -> BinaryIO:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    info = os.fstat(descriptor)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        os.close(descriptor)
        raise StorageError("storage_error")
    return os.fdopen(descriptor, "rb")


def is_snapshot(stream: BinaryIO) -> bool:
    header = stream.read(len(PACKED_SNAPSHOT_MAGIC))
    return header.startswith(b"SQLite format 3\0") or header == PACKED_SNAPSHOT_MAGIC


class Storage:
    def __init__(self, root: Path, marker: Path) -> None:
        self.root = root
        self.marker = marker
        info = root.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "storage_error")
        self.blobs = root / "blobs"
        self.blobs.mkdir(mode=0o700, exist_ok=True)
        info = self.blobs.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "storage_error")
        self.pointer = root / "current.json"
        self.retired = root / "retired-snapshots"

    def retention_proof(self, now: datetime) -> tuple[dict[str, int], datetime] | None:
        """Return the administrator's protected copies and the end of full pruning authority."""
        try:
            descriptor = os.open(self.root / "verified-retention.json",
                                 os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_uid == TRUSTED_MARKER_UID
                        and not stat.S_IMODE(info.st_mode) & 0o022)
                raw = stream.read(MAX_STATE + 1)
            require(len(raw) <= MAX_STATE)
            value = json.loads(raw)
            checked = datetime.fromisoformat(value["verified_at"])
            require(checked.tzinfo is not None and checked <= now)
            entries = value["snapshots"]
            require(type(value["version"]) is int and value["version"] == 1
                    and isinstance(entries, list) and len(entries) == 3)
            moscow = timezone(timedelta(hours=3))
            today = now.astimezone(moscow).date()
            days: set[date] = set()
            protected: dict[str, int] = {}
            for entry in entries:
                day = datetime.fromisoformat(entry["day"]).date()
                require(day.isoformat() == entry["day"] and day not in days
                        and day <= today)
                sha, size = entry["sha256"], entry["bytes"]
                require(hex_digest(sha) and sha not in protected
                        and type(size) is int and 0 < size <= MAX_BLOB
                        and hex_digest(entry["archive_sha256"])
                        and isinstance(entry["drive_file_id"], str)
                        and bool(entry["drive_file_id"]))
                with private_file(self.blobs / sha) as stream:
                    require(os.fstat(stream.fileno()).st_size == size
                            and is_snapshot(stream))
                days.add(day)
                protected[sha] = size
            expires = min(
                checked + RETENTION_TTL,
                datetime.combine(min(days) + timedelta(days=SNAPSHOT_RETENTION_DAYS),
                                 datetime.min.time(), moscow),
            )
            return protected, expires
        except (OSError, ValueError, KeyError, TypeError, StorageError):
            return None

    def verified_retention(self, now: datetime) -> tuple[dict[str, int], datetime] | None:
        proof = self.retention_proof(now)
        return proof if proof is not None and now < proof[1] else None

    def retention_needs_renewal(self, now: datetime) -> bool:
        approved = self.verified_retention(now)
        return approved is None or approved[1] - now <= RETENTION_RENEWAL_LEAD

    def ensure_space(
        self, required: int, extra: set[str] | None = None, *, reclaim_early: bool = False,
    ) -> None:
        """Called under state.lock. Never edits current or interprets SQLite."""
        needs_space = shutil.disk_usage(self.root).free < required
        if not needs_space and not (reclaim_early and self.capacity_low()):
            return
        now = datetime.now(UTC)
        approved = self.retention_proof(now)
        if approved is None:
            require(not needs_space, "storage_capacity")
            return
        try:
            self.prune_verified_snapshots(approved[0], extra, now=now,
                                          only_retired=now >= approved[1])
        except (StorageError, OSError):
            if needs_space:
                raise
        require(shutil.disk_usage(self.root).free >= required, "storage_capacity")

    def prune_verified_snapshots(
        self, approved: dict[str, int], extra: set[str] | None, *,
        now: datetime, only_retired: bool,
    ) -> None:
        recorded = self.read_state()
        self.validate_state(recorded["state"])
        protected = set(approved) | (extra or set())

        def references(value: Any) -> None:
            if isinstance(value, dict):
                for item in value.values():
                    references(item)
            elif isinstance(value, list):
                for item in value:
                    references(item)
            elif hex_digest(value):
                protected.add(value)

        references(recorded["state"])
        snapshots: list[tuple[float, Path]] = []
        for path in self.blobs.iterdir():
            if not hex_digest(path.name):
                continue
            try:
                with private_file(path) as stream:
                    info = os.fstat(stream.fileno())
                    if is_snapshot(stream):
                        snapshots.append((info.st_mtime, path))
                    elif info.st_size <= MAX_STATE:
                        stream.seek(0)
                        raw = stream.read(MAX_STATE + 1)
                        try:
                            envelope = json.loads(raw)
                        except (ValueError, UnicodeError):
                            continue
                        if (isinstance(envelope, dict)
                                and envelope.get("expected_busy_sha256") == recorded["sha"]):
                            require(hashlib.sha256(raw).hexdigest() == path.name,
                                    "storage_capacity")
                            references(envelope)
            except (OSError, StorageError) as error:
                raise StorageError("storage_capacity") from error
        snapshots.sort(key=lambda row: (row[0], row[1].name), reverse=True)
        protected.update(path.name for _, path in snapshots[:8])
        retired = self.retired_snapshots()
        if only_retired:
            current = recorded["state"]["snapshot"]["sha256"]
            if not any(path.name == current for _, path in snapshots):
                return
            previous = next((path.name for _, path in snapshots
                             if path.name != current and path.name in retired), None)
            if previous is None:
                return
            stream, _ = self.blob(previous)
            stream.close()
            protected.add(previous)
            self.protect_daily_snapshots(snapshots, protected, now)
        cutoff = now.timestamp() - 7200
        removed = False
        for modified, path in snapshots:
            if (path.name not in protected and modified < cutoff
                    and (not only_retired or path.name in retired)):
                path.unlink()
                if path.name in retired:
                    (self.retired / path.name).unlink()
                removed = True
        if removed:
            sync_directory(self.blobs)
            if retired:
                sync_directory(self.retired)

    @staticmethod
    def protect_daily_snapshots(
        snapshots: list[tuple[float, Path]], protected: set[str], now: datetime,
    ) -> None:
        moscow = timezone(timedelta(hours=3))
        today = now.astimezone(moscow).date()
        seen: set[date] = set()
        for modified, path in snapshots:
            day = datetime.fromtimestamp(modified, moscow).date()
            if day not in seen and 0 <= (today - day).days < SNAPSHOT_RETENTION_DAYS:
                seen.add(day)
                protected.add(path.name)

    def validate_retired_directory(self) -> None:
        info = self.retired.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o700, "storage_error")

    def retired_snapshots(self) -> set[str]:
        try:
            self.validate_retired_directory()
        except FileNotFoundError:
            return set()
        retired = set()
        for path in self.retired.iterdir():
            if hex_digest(path.name):
                with private_file(path) as marker:
                    require(os.fstat(marker.fileno()).st_size == 0, "storage_error")
                retired.add(path.name)
        return retired

    def record_retired_snapshot(self, snapshot: str) -> None:
        """Record a previously canonical generation under the state lock.

        A crash before publishing the replacement leaves the old pointer protected.
        """
        require(hex_digest(snapshot))
        self.retired.mkdir(mode=0o700, exist_ok=True)
        self.validate_retired_directory()
        marker = self.retired / snapshot
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
        try:
            descriptor = os.open(marker, flags, 0o600)
        except FileExistsError:
            with private_file(marker) as stream:
                require(os.fstat(stream.fileno()).st_size == 0, "storage_error")
        else:
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            sync_directory(self.retired)
            sync_directory(self.root)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        descriptor = os.open(self.root / "state.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                             0o600)
        try:
            info = os.fstat(descriptor)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) & 0o077 == 0, "storage_error")
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def read_state(self) -> dict[str, Any]:
        try:
            with private_file(self.pointer) as stream:
                content = stream.read(MAX_STATE + 1)
        except FileNotFoundError:
            raise StorageError("state_missing") from None
        require(len(content) <= MAX_STATE, "storage_error")
        state = json.loads(content)
        require(isinstance(state, dict), "storage_error")
        return {"state": state, "sha": hashlib.sha256(content).hexdigest()}

    def capacity_low(self) -> bool | None:
        try:
            usage = shutil.disk_usage(self.root)
        except OSError:
            return None
        return usage.free * 5 <= usage.total or usage.free < 2 * CLAIM_HEADROOM

    def blob(self, blob_id: Any) -> tuple[BinaryIO, int]:
        require(hex_digest(blob_id))
        try:
            stream = private_file(self.blobs / blob_id)
        except FileNotFoundError:
            raise StorageError("blob_missing") from None
        size = os.fstat(stream.fileno()).st_size
        if not 0 <= size <= MAX_BLOB:
            stream.close()
            raise StorageError("storage_error")
        digest = hashlib.sha256()
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
        if digest.hexdigest() != blob_id:
            stream.close()
            raise StorageError("storage_error")
        stream.seek(0)
        return stream, size

    def put_blob(self, sha256: Any, size: Any, incoming: BinaryIO) -> dict[str, str]:
        require(hex_digest(sha256) and type(size) is int and 0 <= size <= MAX_BLOB)
        with self.locked():
            self.ensure_space(size + CAPACITY_RESERVE, {sha256})
        descriptor, temporary_name = tempfile.mkstemp(prefix=".upload-", dir=self.blobs)
        temporary = Path(temporary_name)
        try:
            digest = hashlib.sha256()
            with os.fdopen(descriptor, "wb") as stream:
                remaining = size
                while remaining:
                    chunk = incoming.read(min(CHUNK, remaining))
                    require(bool(chunk))
                    remaining -= len(chunk)
                    digest.update(chunk)
                    stream.write(chunk)
                require(not incoming.read(1))
                require(digest.hexdigest() == sha256)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, self.blobs / sha256)
            except FileExistsError:
                existing, existing_size = self.blob(sha256)
                existing.close()
                require(existing_size == size, "storage_error")
            sync_directory(self.blobs)
            return {"blob_id": sha256}
        finally:
            temporary.unlink(missing_ok=True)

    def validate_state(self, state: Any) -> bytes:
        require(isinstance(state, dict))
        require(type(state.get("version")) is int and state["version"] == 1
                and state.get("owner") == "github-actions"
                and state.get("status") in {"ready", "busy"}
                and isinstance(state.get("generation"), str) and bool(state["generation"]))
        cutover = state.get("cutover")
        require(isinstance(cutover, dict) and cutover.get("server_fenced") is True)
        snapshot = state.get("snapshot")
        require(isinstance(snapshot, dict) and hex_digest(snapshot.get("sha256"))
                and snapshot.get("drive_file_id") == snapshot["sha256"])
        stream, size = self.blob(snapshot["sha256"])
        with stream:
            if "storage_encoding" in snapshot:
                raw_size = snapshot.get("sqlite_bytes")
                require(snapshot["storage_encoding"] == "gzip-v1"
                        and type(raw_size) is int and 0 < raw_size <= MAX_SQLITE_BYTES
                        and hex_digest(snapshot.get("sqlite_sha256"))
                        and stream.read(len(PACKED_SNAPSHOT_MAGIC)) == PACKED_SNAPSHOT_MAGIC)
        require(type(snapshot.get("bytes")) is int and snapshot["bytes"] == size)
        return encode(state)

    def install_state(self, content: bytes) -> str:
        descriptor, name = tempfile.mkstemp(prefix=".state-", dir=self.root)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.pointer)
            sync_directory(self.root)
        finally:
            temporary.unlink(missing_ok=True)
        return hashlib.sha256(content).hexdigest()

    def write_state(self, expected_sha: Any, state: Any) -> dict[str, str]:
        require(hex_digest(expected_sha))
        with self.locked():
            recorded = self.read_state()
            require(recorded["sha"] == expected_sha, "conflict")
            content = self.validate_state(state)
            old = recorded["state"]
            require(state["cutover"] == old.get("cutover"))
            if old.get("status") == "ready":
                require(state["status"] == "busy" and state.get("snapshot") == old.get("snapshot")
                        and state["generation"] == old.get("generation")
                        and isinstance(state.get("attempt"), str) and bool(state["attempt"]))
                self.ensure_space(CLAIM_HEADROOM, reclaim_early=True)
            else:
                require(old.get("status") == "busy" and state["status"] == "ready"
                        and state.get("attempt") == old.get("attempt")
                        and state["generation"] == old.get("attempt"))
                previous = old["snapshot"]["sha256"]
                if previous != state["snapshot"]["sha256"]:
                    self.record_retired_snapshot(previous)
            return {"sha": self.install_state(content)}

    def create_state(self, state: Any) -> dict[str, str]:
        content = self.validate_state(state)
        require(state["status"] == "ready", "bootstrap_blocked")
        with self.locked():
            try:
                self.read_state()
            except StorageError as error:
                if error.code != "state_missing":
                    raise
            else:
                raise StorageError("state_exists")
            info = self.marker.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == TRUSTED_MARKER_UID
                    and stat.S_IMODE(info.st_mode) & 0o022 == 0, "bootstrap_blocked")
            descriptor = os.open(self.marker, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                marker_bytes = stream.read(MAX_HEADER + 1)
            require(len(marker_bytes) <= MAX_HEADER, "bootstrap_blocked")
            marker = json.loads(marker_bytes)
            require(isinstance(marker, dict) and marker.get("version") == 1
                    and marker.get("server_writers_fenced") is True
                    and marker.get("snapshot_sha256") == state["snapshot"]["sha256"]
                    and marker.get("snapshot_bytes") == state["snapshot"]["bytes"],
                    "bootstrap_blocked")
            return {"sha": self.install_state(content)}


def serve(storage: Storage, incoming: BinaryIO, outgoing: BinaryIO) -> None:
    header = incoming.readline(MAX_HEADER + 1)
    require(header.endswith(b"\n") and len(header) <= MAX_HEADER)
    request = json.loads(header)
    require(isinstance(request, dict))
    operation = request.get("op")
    if operation == "put_blob":
        require(set(request) == {"op", "sha256", "size"})
        result: dict[str, Any] = storage.put_blob(
            request.get("sha256"), request.get("size"), incoming)
    elif operation in {"get_blob", "verify_blob"}:
        require(set(request) == {"op", "blob_id"})
        if operation == "verify_blob":
            require(not incoming.read(1))
        stream, size = storage.blob(request.get("blob_id"))
        with stream:
            result = {"sha256": request["blob_id"], "size": size}
            if operation == "get_blob":
                outgoing.write(encode(result) + b"\n")
                while chunk := stream.read(CHUNK):
                    outgoing.write(chunk)
                outgoing.flush()
                return
    elif operation == "read_state":
        require(set(request) == {"op"})
        result = storage.read_state()
        result["capacity_low"] = storage.capacity_low()
        result["retention_needs_renewal"] = storage.retention_needs_renewal(datetime.now(UTC))
        result["blob_readback"] = "sha256-v1"
        result["snapshot_codec"] = "gzip-v1"
    elif operation == "health":
        require(set(request) == {"op"})
        try:
            recorded = storage.read_state()
        except StorageError as error:
            if error.code != "state_missing":
                raise
            bootstrapped = False
        else:
            storage.validate_state(recorded["state"])
            bootstrapped = True
        result = {"storage_ready": True, "bootstrapped": bootstrapped}
    elif operation == "write_state":
        require(set(request) == {"op", "expected_sha", "state"})
        result = storage.write_state(request["expected_sha"], request["state"])
    elif operation == "create_state":
        require(set(request) == {"op", "state"})
        result = storage.create_state(request["state"])
    else:
        raise StorageError("invalid_request")
    outgoing.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
    outgoing.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/var/lib/relocant-media-state"))
    parser.add_argument("--cutover-marker", type=Path,
                        default=Path("/etc/relocant-media-state-cutover.json"))
    args = parser.parse_args()
    try:
        require(os.environ.get("SSH_ORIGINAL_COMMAND", "") in {"", HELPER_COMMAND})
        serve(Storage(args.root, args.cutover_marker), sys.stdin.buffer, sys.stdout.buffer)
    except Exception as error:
        code = error.code if isinstance(error, StorageError) else "storage_error"
        sys.stdout.buffer.write(json.dumps({"error": code}).encode() + b"\n")
        sys.stdout.buffer.flush()
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
