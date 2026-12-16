"""Bound a complete SDK call in a disposable, credential-scoped subprocess."""

import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from relocant_media.ai.diagnostics import AI_PHASES
from relocant_media.ai.quota_diagnostics import quota_details, safe_quota

_CLASS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,60}")


class GeminiCallTimeout(TimeoutError):
    phase = "unknown"


@dataclass
class ClaimsRecovery:
    """Разовая вторая попытка извлечения фактов в пределах того же разбора."""

    failed_at: str
    grounded: bool = False


@dataclass
class RankRecovery:
    """Один повтор первоначальной оценки новости, до исправлений ответа."""

    failed_at: str
    validated: bool = False


class GeminiWorkerError(RuntimeError):
    phase = "unknown"
    invalid_response = False
    call_started_at: str | None = None
    transient_http = False
    server_delay = False
    delay_within_30m = False
    claims_recovery: ClaimsRecovery | None = None
    rank_recovery: RankRecovery | None = None
    quota: dict[str, Any] = {}


class GeminiQuotaCooldown(GeminiWorkerError):
    """Local block honoring a previously received server retry delay."""


class IsolatedGeminiProvider:
    def __init__(self, api_key: str, *, model: str, timeout_seconds: float = 330,
                 remaining_seconds: Callable[[], float] | None = None) -> None:
        if not api_key or not model.strip():
            raise ValueError("Gemini credentials and model required")
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 330:
            raise ValueError("Gemini call deadline must be between zero and 330 seconds")
        self._api_key, self._model, self._timeout = api_key, model, timeout_seconds
        self._remaining_seconds = remaining_seconds
        self._cooldown_until = 0.0
        self._last_quota: dict[str, Any] = {}

    def cooldown_remaining(self) -> float:
        """Остаток паузы, запрошенной сервером для этой модели."""
        return max(0.0, self._cooldown_until - time.monotonic())

    def generate_json(self, *, task: str, system_instruction: str, prompt: str,
                      response_schema: dict[str, Any]) -> str:
        if self.cooldown_remaining() > 0:
            blocked = GeminiQuotaCooldown("Gemini server-requested cooldown active")
            blocked.phase, blocked.quota = "quota_cooldown", dict(self._last_quota)
            raise blocked
        timeout = self._timeout
        if self._remaining_seconds is not None:
            remaining = self._remaining_seconds()
            if not math.isfinite(remaining) or remaining <= 0:
                raise GeminiCallTimeout("Gemini operation budget exhausted before call")
            timeout = min(timeout, remaining)
        payload = dict(api_key=self._api_key, model=self._model, task=task,
                       system_instruction=system_instruction, prompt=prompt,
                       response_schema=response_schema,
                       http_timeout_ms=max(1, min(300000, int(timeout * 1000))))
        allowed = {"PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "LANG", "LC_ALL",
                   "PYTHONPATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
        environment = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        try:
            result = subprocess.run(
                [sys.executable, "-m", "relocant_media.ai.gemini_process"],
                input=json.dumps(payload), text=True, encoding="utf-8",
                capture_output=True,
                timeout=timeout, env=environment, check=False,
            )
        except subprocess.TimeoutExpired as expired:
            # subprocess.run kills and waits for the child before raising. No thread
            # continues using the provider after the caller releases worker.lock.
            error = GeminiCallTimeout("Gemini call exceeded its total deadline")
            error.phase = _last_phase(expired.stderr)
            raise error from None
        try:
            response = json.loads(result.stdout)
        except (ValueError, TypeError):
            raise GeminiWorkerError("Gemini worker returned invalid output") from None
        if (result.returncode != 0 or not isinstance(response, dict)
                or not isinstance(response.get("output"), str) or not response["output"].strip()):
            # Only the SDK error class name may be repeated: never messages, requests or keys.
            kind = response.get("error_type") if isinstance(response, dict) else None
            suffix = f" ({kind})" if isinstance(kind, str) and _CLASS_NAME.fullmatch(kind) else ""
            worker_error = GeminiWorkerError(
                f"Gemini worker did not return structured text{suffix}")
            worker_error.phase = _last_phase(result.stderr)
            worker_error.invalid_response = (
                kind == "StructuredOutputError" and worker_error.phase == "http_body_received"
            )
            worker_error.quota = (safe_quota(response.get("quota"))
                                  if isinstance(response, dict) else {})
            worker_error.server_delay = (
                result.returncode == 1 and kind == "GeminiHTTPRejected"
                and worker_error.phase == "http_error_5xx" and isinstance(response, dict)
                and response.get("server_delay") is True
            )
            worker_error.delay_within_30m = (
                worker_error.server_delay and isinstance(response, dict)
                and response.get("delay_within_30m") is True
                and "transient_http" not in response and response.get("quota") == {}
            )
            worker_error.transient_http = (
                not worker_error.server_delay and result.returncode == 1
                and kind == "GeminiHTTPRejected"
                and worker_error.phase == "http_error_5xx" and not worker_error.quota
                and isinstance(response, dict) and response.get("transient_http") is True
            )
            if worker_error.phase == "http_error_429" and worker_error.quota.get("retry_seconds"):
                self._last_quota = worker_error.quota
                self._cooldown_until = time.monotonic() + worker_error.quota["retry_seconds"]
            raise worker_error
        return cast(str, response["output"])


def _last_phase(stderr: str | bytes | None) -> str:
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    phase = "unknown"
    for line in (stderr or "")[-4096:].splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if (isinstance(value, dict) and isinstance(value.get("phase"), str)
                and value["phase"] in AI_PHASES):
            phase = value["phase"]
    return phase


class GeminiSDKDeadlineExceeded(TimeoutError):
    pass


def _deadline_signal(signum: int, frame: object) -> None:
    raise GeminiSDKDeadlineExceeded("Gemini SDK wall-clock deadline exceeded")


def _phase(name: str) -> None:
    print(json.dumps({"phase": name}), file=sys.stderr, flush=True)


def _http_trace(event: str, info: dict[str, Any]) -> None:
    # info contains request/response objects, headers and exception values. Never inspect it.
    suffix = event.split(".", 1)[-1]
    phase = {
        "connect_tcp.started": "http_connect", "start_tls.started": "http_tls",
        "send_request_headers.started": "http_send",
        "receive_response_headers.started": "http_wait_headers",
        "receive_response_body.started": "http_read_body",
        "receive_response_body.complete": "http_body_received",
    }.get(suffix)
    if phase is not None:
        _phase(phase)


class GeminiHTTPRejected(RuntimeError):
    """HTTP failure must not enter the SDK's normalized retry/backoff path."""

    quota: dict[str, Any] = {}
    transient_http = False
    server_delay = False
    delay_within_30m = False


def _delay_within_30m(headers: Any) -> bool:
    """Только однозначная числовая задержка. Даты и повторные заголовки исключены."""
    seconds = headers.get("retry-after")
    millis = headers.get("retry-after-ms")
    if (seconds is None) == (millis is None):
        return False
    value = seconds if seconds is not None else millis
    return (isinstance(value, str) and re.fullmatch(r"[0-9]{1,7}", value) is not None
            and int(value) <= (1800 if seconds is not None else 1_800_000))


def _trace_response(response: Any) -> None:
    status = response.status_code
    if status >= 400:
        phase = "http_error_429" if status == 429 else (
            "http_error_5xx" if status >= 500 else "http_error_4xx")
        _phase(phase)
        rejected = GeminiHTTPRejected("Gemini HTTP request rejected; automatic retry disabled")
        # Любое указание задержки исключает повтор в этом проходе.
        rejected.server_delay = "retry-after" in response.headers or (
            "retry-after-ms" in response.headers)
        if status in (500, 502, 503, 504):
            rejected.transient_http = not rejected.server_delay
            if rejected.server_delay:
                rejected.delay_within_30m = _delay_within_30m(response.headers)
        if status == 429:
            content = bytearray()
            remaining = (signal.getitimer(signal.ITIMER_REAL)[0]
                         if hasattr(signal, "getitimer") else 0)
            started = time.monotonic()
            previous_handler = None
            if hasattr(signal, "setitimer"):
                previous_handler = signal.signal(signal.SIGALRM, _deadline_signal)
                signal.setitimer(signal.ITIMER_REAL, min(remaining, 2) if remaining else 2)
            try:
                for chunk in response.iter_bytes(chunk_size=8192):
                    content.extend(chunk)
                    if len(content) > 32768:
                        break
                payload = json.loads(content) if len(content) <= 32768 else None
            except Exception:
                # Optional diagnostics must not revive SDK retries or print body errors.
                payload = None
            finally:
                if hasattr(signal, "setitimer"):
                    if previous_handler is not None:
                        signal.signal(signal.SIGALRM, previous_handler)
                    signal.setitimer(signal.ITIMER_REAL,
                                     max(.001, remaining - (time.monotonic() - started))
                                     if remaining else 0)
            rejected.quota = quota_details(payload, response.headers.get("retry-after", ""))
            _phase(phase)
        raise rejected


def _trace_request(request: Any) -> None:
    _phase("http_request")
    request.extensions["trace"] = _http_trace


def _worker_main() -> None:
    try:
        _phase("import_sdk")
        from google import genai

        from relocant_media.ai.gemini import GeminiStructuredProvider

        request = json.load(sys.stdin)
        _phase("initialize_client")
        if hasattr(signal, "setitimer"):
            signal.signal(signal.SIGALRM, _deadline_signal)
            signal.setitimer(signal.ITIMER_REAL, request["http_timeout_ms"] / 1000)
        client = genai.Client(api_key=request["api_key"],
                              http_options={"timeout": request["http_timeout_ms"],
                                            "retry_options": {"attempts": 0},
                                            "client_args": {"event_hooks": {
                                                "request": [_trace_request],
                                                "response": [_trace_response]}}})
        try:
            provider = GeminiStructuredProvider(request["api_key"],
                                                model=request["model"], client=client,
                                                timeout_seconds=request["http_timeout_ms"] / 1000)
            _phase("sdk_call")
            output = provider.generate_json(**{k: request[k] for k in (
                "task", "system_instruction", "prompt", "response_schema")})
        finally:
            if hasattr(signal, "setitimer"):
                signal.setitimer(signal.ITIMER_REAL, 0)
            if sys.exc_info()[0] is None:
                _phase("close_client")
            client.close()
        print(json.dumps({"output": output}))
    except Exception as error:
        # Never print exception values, requests, keys, or SDK stderr.
        print(json.dumps({"error_type": type(error).__name__,
                          **({"transient_http": True} if type(error) is GeminiHTTPRejected
                             and error.transient_http else {}),
                          **({"server_delay": True} if type(error) is GeminiHTTPRejected
                             and error.server_delay else {}),
                          **({"delay_within_30m": True} if type(error) is GeminiHTTPRejected
                             and error.delay_within_30m else {}),
                          "quota": safe_quota(getattr(error, "quota", None))}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    _worker_main()
