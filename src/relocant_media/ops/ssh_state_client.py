"""Strict SSH transport to the storage-only helper; no editorial work runs remotely."""
from __future__ import annotations

import argparse
import atexit
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_BLOB = 256 * 1024 * 1024
MAX_HEADER = 1024 * 1024
MAX_STATE = 512 * 1024
MIN_COMPRESSED_UPLOAD = 1024 * 1024
REQUEST_TIMEOUT = 180
MAX_UPLOAD_TIMEOUT = 18 * 60
UPLOAD_BYTES_PER_SECOND = 96 * 1024
REMOTE_HELPER = "/usr/local/libexec/relocant-media/ssh-state-storage"
RETRY_SAFE_OPERATIONS = frozenset({"health", "read_state", "get_blob", "verify_blob", "put_blob"})
RECONNECT_DELAYS = (1, 5, 15, 30, 60, 100)
ERRORS = frozenset({"state_missing", "blob_missing", "state_exists", "conflict",
                    "invalid_request", "storage_error", "bootstrap_blocked", "storage_capacity"})


REASONS = frozenset({"timeout", "ssh_unavailable", "ssh_no_response", "oversize_response",
                     "bad_header", "bad_json", "bad_result", "remote_exit", "oversize_body"})


class SSHStorageError(RuntimeError):
    def __init__(self, code: str, reason: str | None = None) -> None:
        self.code = code if code in ERRORS else "storage_error"
        # Fixed vocabulary only: remote stderr and paths never reach logs.
        self.reason = reason if reason in REASONS else None
        super().__init__(f"SSH storage blocked: {self.code}"
                         + (f" ({self.reason})" if self.reason else ""))


def _sha(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("storage SHA256 required")
    return value


def _state_digest(state: dict[str, Any]) -> str:
    content = json.dumps(state, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                         allow_nan=False).encode()
    if len(content) > MAX_STATE:
        raise ValueError("canonical state exceeds bound")
    return hashlib.sha256(content).hexdigest()


def _file(value: str, *, private: bool) -> Path:
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
        raise ValueError("absolute SSH credential file path required")
    path = Path(value)
    if path.is_symlink() or not path.is_file():
        raise ValueError("existing SSH credential file required")
    info = path.stat()
    if not info.st_size or not stat.S_ISREG(info.st_mode):
        raise ValueError("nonempty SSH credential file required")
    if info.st_mode & (0o077 if private else 0o022):
        raise ValueError("SSH credential file permissions are too broad")
    if private and info.st_uid != os.geteuid():
        raise ValueError("SSH private key must belong to the runner user")
    return path


@dataclass(frozen=True)
class SSHConfig:
    host: str
    user: str
    port: int
    key: Path
    known_hosts: Path
    multiplex: bool = False

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> SSHConfig:
        host = environment.get("EDITORIAL_SSH_HOST", "")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if (not host or len(host) > 253 or any(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) is None
                for label in host.split(".")
            )):
                raise ValueError("valid storage SSH host required") from None
        user = environment.get("EDITORIAL_SSH_USER", "")
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or user == "root":
            raise ValueError("dedicated non-root storage SSH user required")
        raw_port = environment.get("EDITORIAL_SSH_PORT", "22")
        if not re.fullmatch(r"[0-9]{1,5}", raw_port) or not 1 <= int(raw_port) <= 65535:
            raise ValueError("valid storage SSH port required")
        return cls(host, user, int(raw_port),
                   _file(environment.get("EDITORIAL_SSH_KEY_PATH", ""), private=True),
                   _file(environment.get("EDITORIAL_SSH_KNOWN_HOSTS_PATH", ""), private=False),
                   multiplex=os.name == "posix" and environment.get("GITHUB_ACTIONS") == "true")

    def command(self, *, compress: bool = False, control: Path | None = None,
                close: bool = False) -> list[str]:
        multiplex = []
        if control is not None:
            multiplex = ["-S", str(control), "-O", "exit"] if close else [
                "-S", str(control), "-oControlMaster=auto", "-oControlPersist=75m",
            ]
        return ["ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes",
                "-oCompression=yes" if compress else "-oCompression=no",
                "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={self.known_hosts}",
                "-oGlobalKnownHostsFile=/dev/null", "-oIdentityAgent=none", "-oIdentitiesOnly=yes",
                "-oPasswordAuthentication=no", "-oKbdInteractiveAuthentication=no",
                "-oPreferredAuthentications=publickey", "-oForwardAgent=no",
                "-oClearAllForwardings=yes", "-oConnectTimeout=15",
                "-oServerAliveInterval=15", "-oServerAliveCountMax=2",
                *multiplex, "-i", str(self.key), "-p", str(self.port), "--",
                f"{self.user}@{self.host}", *([] if close else [REMOTE_HELPER])]


def _upload_timeout(size: int) -> int:
    # В №13781 за три минуты приходило лишь 27 из 93 МБ. При повторе
    # файл передаётся с начала. Оставляем 30 секунд на соединение и проверку.
    seconds = (size + UPLOAD_BYTES_PER_SECOND - 1) // UPLOAD_BYTES_PER_SECOND
    return min(MAX_UPLOAD_TIMEOUT, max(REQUEST_TIMEOUT, 30 + seconds))


class SSHStateClient:
    """Immutable blobs and CAS pointer share one dedicated storage-only SSH endpoint."""

    def __init__(self, config: SSHConfig) -> None:
        self.config = config
        self._remote_blob_readback = False
        self.retention_needs_renewal: bool | None = None
        self.packed_snapshots = False
        self._control: tempfile.TemporaryDirectory[str] | None = None

    def _control_path(self, compress: bool) -> Path | None:
        if not self.config.multiplex:
            return None
        if self._control is None:
            self._control = tempfile.TemporaryDirectory(prefix="relocant-ssh-", dir="/tmp")
            atexit.register(self._close_transport)
        return Path(self._control.name) / ("bulk" if compress else "control")

    def _close_transport(self) -> None:
        if self._control is None:
            return
        for name in ("control", "bulk"):
            socket = Path(self._control.name) / name
            if socket.exists():
                try:
                    subprocess.run(self.config.command(control=socket, close=True),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=3, check=False)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        self._control.cleanup()
        self._control = None

    def exchange(
        self, request: dict[str, Any], payload: bytes = b"",
    ) -> tuple[dict[str, Any], bytes]:
        # Only immutable writes and reads tolerate an unknown transport outcome.
        # Pointer CAS/create must stay single-shot; never retry the worker itself.
        operation = request.get("op")
        retry_safe = isinstance(operation, str) and operation in RETRY_SAFE_OPERATIONS
        fresh_upload = False
        for attempt in range(len(RECONNECT_DELAYS) + 1):
            try:
                if fresh_upload:
                    return self.exchange_once(request, payload, fresh_upload=True)
                return self.exchange_once(request, payload)
            except SSHStorageError as error:
                delays = RECONNECT_DELAYS if error.reason == "ssh_no_response" else (1, 2)
                if not retry_safe or error.code != "storage_error" or attempt >= len(delays):
                    raise
                if (operation == "put_blob" and error.reason == "timeout"
                        and len(payload) >= MIN_COMPRESSED_UPLOAD):
                    fresh_upload = True
                time.sleep(delays[attempt])
        raise AssertionError("unreachable SSH retry state")

    def exchange_once(
        self, request: dict[str, Any], payload: bytes = b"", *, fresh_upload: bool = False,
    ) -> tuple[dict[str, Any], bytes]:
        header = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
        if len(header) > MAX_HEADER or len(payload) > MAX_BLOB:
            raise ValueError("SSH storage request exceeds bound")
        operation = request.get("op")
        compress = operation == "get_blob" or (
            operation == "put_blob" and len(payload) >= MIN_COMPRESSED_UPLOAD
        )
        # После тайм-аута отдельно подключаемся к хранилищу. Не умножаем
        # увеличенный лимит на число попыток и не переиспользуем зависший канал.
        control = None if fresh_upload else self._control_path(compress)
        timeout = (_upload_timeout(len(payload))
                   if operation == "put_blob" and not fresh_upload else REQUEST_TIMEOUT)
        # A private temporary file avoids buffering an entire response twice in RAM.
        # Remote diagnostics are never copied to Actions logs or exception messages.
        with tempfile.TemporaryFile() as response:
            try:
                process = subprocess.run(
                    self.config.command(compress=compress, control=control),
                    input=header + payload,
                    stdout=response, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
                )
            except subprocess.TimeoutExpired:
                raise SSHStorageError("storage_error", "timeout") from None
            except OSError:
                raise SSHStorageError("storage_error", "ssh_unavailable") from None
            if response.tell() > MAX_HEADER + MAX_BLOB:
                raise SSHStorageError("storage_error", "oversize_response")
            response.seek(0)
            raw_header = response.readline(MAX_HEADER + 1)
            if not raw_header and process.returncode == 255:
                raise SSHStorageError("storage_error", "ssh_no_response")
            if not raw_header.endswith(b"\n") or len(raw_header) > MAX_HEADER:
                raise SSHStorageError("storage_error", "bad_header")
            try:
                result = json.loads(raw_header)
            except (ValueError, UnicodeError):
                raise SSHStorageError("storage_error", "bad_json") from None
            if not isinstance(result, dict):
                raise SSHStorageError("storage_error", "bad_result")
            if "error" in result:
                code = result["error"]
                raise SSHStorageError(code if isinstance(code, str) and code in ERRORS
                                      else "storage_error")
            if process.returncode != 0:
                raise SSHStorageError("storage_error", "remote_exit")
            body = response.read(MAX_BLOB + 1)
            if len(body) > MAX_BLOB:
                raise SSHStorageError("storage_error", "oversize_body")
            return result, body

    def health(self) -> dict[str, bool]:
        result, body = self.exchange({"op": "health"})
        if (body or result.get("storage_ready") is not True
                or type(result.get("bootstrapped")) is not bool):
            raise SSHStorageError("storage_error")
        return {"storage_ready": True, "bootstrapped": result["bootstrapped"]}

    def read(self) -> tuple[dict[str, Any], str]:
        state, sha, _ = self.read_status()
        return state, sha

    def read_status(self) -> tuple[dict[str, Any], str, bool | None]:
        result, body = self.exchange({"op": "read_state"})
        state = result.get("state")
        if body or not isinstance(state, dict):
            raise SSHStorageError("storage_error")
        sha = _sha(result.get("sha"))
        if _state_digest(state) != sha:
            raise SSHStorageError("storage_error")
        self._remote_blob_readback = result.get("blob_readback") == "sha256-v1"
        self.packed_snapshots = result.get("snapshot_codec") == "gzip-v1"
        retention = result.get("retention_needs_renewal")
        self.retention_needs_renewal = retention if type(retention) is bool else None
        capacity = result.get("capacity_low")
        return state, sha, capacity if type(capacity) is bool else None

    def write(self, state: dict[str, Any], sha: str) -> str:
        expected = _state_digest(state)
        result, body = self.exchange({"op": "write_state", "expected_sha": _sha(sha),
                                      "state": state})
        if body or _sha(result.get("sha")) != expected:
            raise SSHStorageError("storage_error")
        return expected

    def require_empty(self) -> None:
        try:
            self.read()
        except SSHStorageError as error:
            if error.code == "state_missing":
                return
            raise
        raise SSHStorageError("state_exists")

    def create(self, state: dict[str, Any]) -> None:
        expected = _state_digest(state)
        result, body = self.exchange({"op": "create_state", "state": state})
        if body or _sha(result.get("sha")) != expected:
            raise SSHStorageError("storage_error")
        actual, sha = self.read()
        if actual != state or sha != expected:
            raise SSHStorageError("storage_error")

    def download(self, file_id: str) -> bytes:
        result, body = self.exchange({"op": "get_blob", "blob_id": _sha(file_id)})
        if (type(result.get("size")) is not int or result["size"] != len(body)
                or _sha(result.get("sha256")) != file_id
                or hashlib.sha256(body).hexdigest() != file_id):
            raise SSHStorageError("storage_error")
        return body

    def checkpoint(self, state: dict[str, Any], expected_sha: str, path: Path) -> str:
        """Retain finalization intent independently of the mutable canonical pointer.

        Recovery remains explicit: the recorded CAS digest never authorizes an
        age-based unlock, and a checkpoint cannot prove that a writer has stopped.
        """
        if state.get("status") != "ready":
            raise ValueError("ready checkpoint required")
        envelope = {"version": 1, "expected_busy_sha256": _sha(expected_sha),
                    "state": state}
        content = json.dumps(envelope, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode()
        if len(content) > MAX_STATE:
            raise ValueError("checkpoint exceeds bound")
        with path.open("xb") as stream:
            stream.write(content)
        return self.upload(path, "checkpoint")

    def upload(self, path: Path, folder: str) -> str:
        # folder is a legacy interface argument; SSH requests never contain filesystem paths.
        if path.stat().st_size > MAX_BLOB:
            raise ValueError("SSH snapshot exceeds bound")
        content = path.read_bytes()
        blob_id = hashlib.sha256(content).hexdigest()
        result, body = self.exchange({"op": "put_blob", "sha256": blob_id,
                                      "size": len(content)}, content)
        if body or _sha(result.get("blob_id")) != blob_id:
            raise SSHStorageError("storage_error")
        if self._remote_blob_readback:
            try:
                verified, extra = self.exchange({"op": "verify_blob", "blob_id": blob_id})
            except SSHStorageError as error:
                if error.code != "invalid_request":
                    raise
                # The endpoint can be rolled back after read_state advertised support.
                self._remote_blob_readback = False
            else:
                if (extra or verified.get("sha256") != blob_id
                        or type(verified.get("size")) is not int
                        or verified["size"] != len(content)):
                    raise SSHStorageError("storage_error")
                return blob_id
        if self.download(blob_id) != content:
            raise SSHStorageError("storage_error")
        return blob_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", required=True,
                        help="check SSH storage access without bootstrap or editorial work")
    parser.parse_args()
    try:
        storage = SSHStateClient(SSHConfig.from_environment(os.environ))
        result = storage.health()
    except Exception as error:
        code = error.code if isinstance(error, SSHStorageError) else "configuration_error"
        print(json.dumps({"storage_ready": False, "error": code}))
        raise SystemExit(1) from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
