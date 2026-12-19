import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from relocant_media.ops import ssh_state_client as client


@pytest.fixture
def storage():
    return client.SSHStateClient(client.SSHConfig(
        "storage.example", "editorial_state", 22, Path("test-key"), Path("known-hosts")))


@pytest.mark.parametrize("operation,size,compression", [
    ("get_blob", 0, "yes"),
    ("put_blob", client.MIN_COMPRESSED_UPLOAD, "yes"),
    ("put_blob", client.MIN_COMPRESSED_UPLOAD - 1, "no"),
    ("verify_blob", 0, "no"),
    ("read_state", 0, "no"),
    ("write_state", 0, "no"),
])
def test_only_blob_transfers_request_ssh_compression(storage, operation, size, compression,
                                                     monkeypatch):
    request = {"op": operation}
    payload = b"a" * size

    def run(command, **kwargs):
        assert f"-oCompression={compression}" in command
        header, _, content = kwargs["input"].partition(b"\n")
        assert json.loads(header) == request
        assert content == payload
        kwargs["stdout"].write(b"{}\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(client.subprocess, "run", run)
    assert storage.exchange_once(request, payload) == ({}, b"")


@pytest.mark.parametrize("size,expected", [
    (0, 180), (client.MAX_STATE, 180), (150 * 96 * 1024, 180),
    (150 * 96 * 1024 + 1, 181), (92_996_244, 977), (client.MAX_BLOB, 1080),
])
def test_upload_time_is_bounded_and_rounded_up(size, expected):
    assert client._upload_timeout(size) == expected


@pytest.mark.parametrize("succeed", [True, False])
def test_long_upload_timeout_only_once_then_reconnect(storage, monkeypatch, succeed):
    data = b"x" * client.MIN_COMPRESSED_UPLOAD
    request = {"op": "put_blob", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(client, "UPLOAD_BYTES_PER_SECOND", 1024)
    monkeypatch.setattr(storage, "_control_path", lambda compress: Path("/test/bulk"))
    calls = []
    pauses = []

    def run(command, **kwargs):
        header, _, payload = kwargs["input"].partition(b"\n")
        assert json.loads(header) == request and payload == data
        assert "-oStrictHostKeyChecking=yes" in command
        calls.append((kwargs["timeout"], "-S" in command))
        if not succeed or len(calls) == 1:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        kwargs["stdout"].write(b'{"ok":true}\n')
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(client.subprocess, "run", run)
    monkeypatch.setattr(client.time, "sleep", pauses.append)
    if succeed:
        assert storage.exchange(request, data) == ({"ok": True}, b"")
        assert calls == [(1054, True), (180, False)] and pauses == [1]
    else:
        with pytest.raises(client.SSHStorageError) as caught:
            storage.exchange(request, data)
        assert caught.value.reason == "timeout"
        assert calls == [(1054, True), (180, False), (180, False)] and pauses == [1, 2]


@pytest.mark.parametrize("operation", ["health", "read_state", "get_blob", "put_blob"])
def test_safe_transport_retries_exact_request_and_payload(storage, monkeypatch, operation):
    calls = []
    pauses = []
    request = {"op": operation, "sha256": "a" * 64, "size": 7}
    payload = b"payload"

    def run(command, **kwargs):
        calls.append(kwargs["input"])
        if len(calls) < 3:
            raise OSError("private transport failure")
        kwargs["stdout"].write(b'{"ok":true}\n')
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(client.subprocess, "run", run)
    monkeypatch.setattr(client.time, "sleep", pauses.append)
    assert storage.exchange(request, payload) == ({"ok": True}, b"")
    expected = json.dumps(request, separators=(",", ":")).encode() + b"\n" + payload
    assert calls == [expected] * 3
    assert pauses == [1, 2]


def test_transport_storage_error_stops_after_three_attempts(storage, monkeypatch):
    calls = []
    pauses = []

    def once(request, payload=b""):
        calls.append((request.copy(), payload))
        raise client.SSHStorageError("storage_error")

    monkeypatch.setattr(storage, "exchange_once", once)
    monkeypatch.setattr(client.time, "sleep", pauses.append)
    with pytest.raises(client.SSHStorageError, match="storage_error"):
        storage.exchange({"op": "get_blob", "blob_id": "a" * 64})
    assert len(calls) == 3 and pauses == [1, 2]


def test_ssh_accept_limit_can_clear_before_immutable_upload_is_retried(storage, monkeypatch):
    calls = []
    pauses = []

    def run(command, **kwargs):
        calls.append(kwargs["input"])
        if len(calls) <= len(client.RECONNECT_DELAYS):
            return subprocess.CompletedProcess(command, 255)
        kwargs["stdout"].write(b'{"ok":true}\n')
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(client.subprocess, "run", run)
    monkeypatch.setattr(client.time, "sleep", pauses.append)
    request = {"op": "put_blob"}
    assert storage.exchange(request, b"snapshot") == ({"ok": True}, b"")
    assert calls == [b'{"op":"put_blob"}\nsnapshot'] * (len(client.RECONNECT_DELAYS) + 1)
    assert pauses == list(client.RECONNECT_DELAYS)


def test_empty_ssh_failure_is_distinct_from_a_truncated_response(storage, monkeypatch):
    def run(command, **kwargs):
        kwargs["stdout"].write(run.response)
        return subprocess.CompletedProcess(command, 255)

    monkeypatch.setattr(client.subprocess, "run", run)
    for response, reason in [(b"", "ssh_no_response"), (b'{"partial"', "bad_header")]:
        run.response = response
        with pytest.raises(client.SSHStorageError) as caught:
            storage.exchange({"op": "write_state"})
        assert caught.value.reason == reason


def test_workflow_reuses_control_and_bulk_connections(storage, tmp_path, monkeypatch):
    storage.config = replace(storage.config, multiplex=True)
    transport_dir = client.tempfile.TemporaryDirectory(dir=tmp_path)
    monkeypatch.setattr(client.tempfile, "TemporaryDirectory", lambda **kwargs: transport_dir)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        kwargs["stdout"].write(b"{}\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(client.subprocess, "run", run)
    try:
        for operation in ("read_state", "get_blob", "get_blob", "verify_blob"):
            storage.exchange_once({"op": operation})
        sockets = [command[command.index("-S") + 1] for command in commands]
        assert sockets[0] == sockets[3] != sockets[1] == sockets[2]
        assert all("-oControlMaster=auto" in command for command in commands)
    finally:
        storage._close_transport()


@pytest.mark.parametrize("code", sorted(client.ERRORS - {"storage_error"}))
def test_permanent_storage_errors_are_not_retried(storage, monkeypatch, code):
    calls = []

    def once(request, payload=b""):
        calls.append(request)
        raise client.SSHStorageError(code)

    monkeypatch.setattr(storage, "exchange_once", once)
    monkeypatch.setattr(client.time, "sleep", lambda delay: pytest.fail("unexpected backoff"))
    with pytest.raises(client.SSHStorageError) as error:
        storage.exchange({"op": "get_blob", "blob_id": "a" * 64})
    assert error.value.code == code and len(calls) == 1


@pytest.mark.parametrize("operation", ["write_state", "create_state"])
def test_pointer_operations_remain_single_shot(storage, monkeypatch, operation):
    calls = []

    def once(request, payload=b""):
        calls.append((request, payload))
        raise client.SSHStorageError("storage_error")

    monkeypatch.setattr(storage, "exchange_once", once)
    monkeypatch.setattr(client.time, "sleep", lambda delay: pytest.fail("pointer retried"))
    with pytest.raises(client.SSHStorageError):
        if operation == "write_state":
            storage.write({"status": "busy", "attempt": "test-attempt"}, "a" * 64)
        else:
            storage.create({"status": "ready", "generation": "test-generation"})
    assert len(calls) == 1 and calls[0][0]["op"] == operation


def test_put_blob_lost_ack_retries_same_content_then_verifies_readback(
    storage, tmp_path, monkeypatch,
):
    path = tmp_path / "blob"
    content = b"immutable snapshot bytes"
    path.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    blobs = {}
    puts = []
    pauses = []

    def run(command, **kwargs):
        raw_header, _, payload = kwargs["input"].partition(b"\n")
        request = json.loads(raw_header)
        if request["op"] == "put_blob":
            puts.append(kwargs["input"])
            assert request == {"op": "put_blob", "sha256": digest, "size": len(content)}
            assert hashlib.sha256(payload).hexdigest() == digest
            if digest in blobs:
                assert blobs[digest] == payload
            blobs[digest] = payload
            if len(puts) == 1:
                # The server stored the immutable blob but the reply was lost.
                raise OSError("lost acknowledgement")
            response = {"blob_id": digest}
            body = b""
        else:
            assert request == {"op": "get_blob", "blob_id": digest}
            response = {"sha256": digest, "size": len(content)}
            body = blobs[digest]
        kwargs["stdout"].write(json.dumps(response).encode() + b"\n" + body)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(client.subprocess, "run", run)
    monkeypatch.setattr(client.time, "sleep", pauses.append)
    assert storage.upload(path, "ssh_blobs") == digest
    assert puts[0] == puts[1] and len(puts) == 2
    assert blobs == {digest: content} and pauses == [1]
