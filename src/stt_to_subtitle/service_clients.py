"""HTTP clients for the independent STT and translation services."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
import hashlib
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, ContextManager
from urllib.parse import quote

import requests

from .contracts import validate_transcript, validate_translation_items
from .external_models import EXTERNAL_MODEL_DEFAULT_URLS
from .transcription_progress import parse_stage_progress
from .translation_prompt import KOREAN_JAV_DRAFT_PROMPT

LOGGER = logging.getLogger(__name__)
TRANSCRIPTION_FAILURE_SCOPES = frozenset(
    {"job", "backend", "service", "configuration"}
)
RequestObserver = Callable[[Mapping[str, Any]], None]


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _optional_failure_scope(value: Any) -> str | None:
    return value if value in TRANSCRIPTION_FAILURE_SCOPES else None


class ExternalServiceError(RuntimeError):
    """An external stage cannot currently make progress."""


class RemoteTranscriptionNotFound(ExternalServiceError):
    """The persisted remote transcription ID no longer exists."""


class RemoteTranscriptionFailed(RuntimeError):
    """The remote worker completed with a non-recoverable job failure."""

    def __init__(
        self,
        message: str,
        *,
        failure_code: str | None,
        retryable: bool | None = None,
        failure_scope: str | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_code = failure_code
        self.retryable = retryable
        self.failure_scope = failure_scope


class TranslationResponseIDError(ExternalServiceError):
    """The translation server returned a different segment ID set."""


class TranslationResponseFormatError(ExternalServiceError):
    """The translation server returned a truncated or malformed payload."""


class TranslationPaused(RuntimeError):
    """Translation stopped cleanly after a persisted logical batch."""


class TranslationDeferred(RuntimeError):
    """Translation yielded because a shared accelerator is reserved for STT."""


class OperationStopped(RuntimeError):
    """A local pipeline stage reached a safe user-requested stop point."""


def _recoverable_translation_batch_error(error: ExternalServiceError) -> bool:
    if isinstance(
        error,
        (TranslationResponseIDError, TranslationResponseFormatError),
    ):
        return True
    message = str(error).casefold()
    return any(
        marker in message
        for marker in (
            "context size has been exceeded",
            "context length exceeded",
            "context_length_exceeded",
            "maximum context length",
            "context window exceeded",
        )
    )


class RequestConcurrencyLimiter:
    """Share an adjustable concurrent-request limit across service clients."""

    def __init__(self, limit: int) -> None:
        self._condition = threading.Condition()
        self._active = 0
        self._limit = 1
        self.set_limit(limit)

    def set_limit(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("request concurrency limit must be at least 1")
        with self._condition:
            self._limit = limit
            self._condition.notify_all()

    @contextmanager
    def slot(self) -> Iterator[None]:
        with self._condition:
            while self._active >= self._limit:
                self._condition.wait()
            self._active += 1
        try:
            yield
        finally:
            with self._condition:
                self._active -= 1
                self._condition.notify_all()


def _safe_error(response: requests.Response) -> str:
    try:
        body = response.json()
    except (ValueError, requests.JSONDecodeError):
        body = response.text.strip()
    return str(body)[:1000] or f"HTTP {response.status_code}"


class RetryingJSONClient:
    def __init__(
        self,
        *,
        token: str,
        connect_timeout: float = 10.0,
        read_timeout: float = 120.0,
        attempts: int = 3,
        request_limiter: RequestConcurrencyLimiter | None = None,
        service_name: str = "external",
        request_observer: RequestObserver | None = None,
    ) -> None:
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        self.token = token
        self.timeout = (connect_timeout, read_timeout)
        self.attempts = attempts
        self.request_limiter = request_limiter
        self.service_name = service_name.strip() or "external"
        self.request_observer = request_observer
        self._session_local = threading.local()

    @property
    def session(self) -> requests.Session:
        session = getattr(self._session_local, "session", None)
        if session is None:
            session = requests.Session()
            self._session_local.session = session
        return session

    @property
    def headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        transient_statuses = {408, 429, 500, 502, 503, 504}
        metric_operation = str(
            kwargs.pop("metric_operation", method.lower())
        ).strip() or method.lower()
        last_error: BaseException | None = None
        for attempt in range(1, self.attempts + 1):
            started = time.monotonic()
            try:
                request_slot: ContextManager[None] = (
                    self.request_limiter.slot()
                    if self.request_limiter is not None
                    else nullcontext()
                )
                with request_slot:
                    response = self.session.request(
                        method,
                        url,
                        timeout=self.timeout,
                        **kwargs,
                    )
                retrying = (
                    response.status_code in transient_statuses
                    and attempt < self.attempts
                )
                if 200 <= response.status_code < 400:
                    outcome = "success"
                elif retrying:
                    outcome = "retry"
                elif response.status_code in transient_statuses:
                    outcome = "exhausted"
                else:
                    outcome = "http_error"
                self._observe_request(
                    operation=metric_operation,
                    outcome=outcome,
                    attempt=attempt,
                    elapsed_seconds=time.monotonic() - started,
                    status_code=response.status_code,
                )
                if not retrying:
                    return response
                response.close()
            except requests.RequestException as error:
                last_error = error
                self._observe_request(
                    operation=metric_operation,
                    outcome=(
                        "retry" if attempt < self.attempts else "exhausted"
                    ),
                    attempt=attempt,
                    elapsed_seconds=time.monotonic() - started,
                    error_type=error.__class__.__name__,
                )
                if attempt == self.attempts:
                    break
            delay = float(2 ** (attempt - 1))
            LOGGER.warning(
                "external request failed; retrying in %.0fs (%d/%d)",
                delay,
                attempt,
                self.attempts,
            )
            time.sleep(delay)
        raise ExternalServiceError(
            f"external service is unavailable after {self.attempts} attempts: "
            f"{last_error}"
        ) from last_error

    def _observe_request(
        self,
        *,
        operation: str,
        outcome: str,
        attempt: int,
        elapsed_seconds: float,
        status_code: int | None = None,
        error_type: str | None = None,
    ) -> None:
        if self.request_observer is None:
            return
        observation: dict[str, Any] = {
            "service": self.service_name,
            "operation": operation,
            "outcome": outcome,
            "attempt": attempt,
            "elapsed_seconds": max(0.0, elapsed_seconds),
        }
        if status_code is not None:
            observation["status_code"] = status_code
        if error_type is not None:
            observation["error_type"] = error_type
        try:
            self.request_observer(observation)
        except Exception:
            LOGGER.exception("external request observer failed")


class STTAPIClient(RetryingJSONClient):
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        attempts: int = 3,
        connect_timeout: float = 10.0,
        read_timeout: float = 300.0,
        request_observer: RequestObserver | None = None,
    ) -> None:
        super().__init__(
            token=token,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            attempts=attempts,
            service_name="stt",
            request_observer=request_observer,
        )
        self.base_url = base_url.rstrip("/")

    def check_readiness(self) -> Mapping[str, Any]:
        response = self.request(
            "GET",
            f"{self.base_url}/readyz",
            headers=self.headers,
            metric_operation="readiness",
        )
        if response.status_code != 200:
            raise ExternalServiceError(
                "transcription server is not ready: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise ExternalServiceError(
                "transcription readiness response is invalid"
            ) from error
        if not isinstance(payload, Mapping) or payload.get("status") != "ready":
            raise ExternalServiceError(
                "transcription readiness response is invalid"
            )
        return payload

    def transcribe(
        self,
        audio_path: Path,
        *,
        options: Mapping[str, Any],
        idempotency_key: str,
        existing_job_id: str | None = None,
        on_job_created: Callable[[str], None] | None = None,
        on_progress: Callable[[Mapping[str, Any]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        job_id = existing_job_id
        may_requeue_existing = existing_job_id is not None
        while True:
            stop_initiated = False
            try:
                if should_stop is not None and should_stop():
                    raise OperationStopped("transcription stop requested")
                if job_id is None:
                    job_id = self._submit(
                        audio_path,
                        options=options,
                        idempotency_key=idempotency_key,
                    )
                    if on_job_created is not None:
                        on_job_created(job_id)

                status_payload = self._wait_for_terminal_status(
                    job_id,
                    on_progress=on_progress,
                    should_stop=should_stop,
                )
            except RemoteTranscriptionNotFound:
                if not may_requeue_existing:
                    raise
                may_requeue_existing = False
                job_id = None
                continue
            except OperationStopped:
                if job_id is None:
                    raise
                stop_initiated = True
                status_payload = self.cancel_job_and_wait(job_id)
            remote_status = str(status_payload["status"])
            if remote_status == "completed":
                break
            if remote_status == "cancelled":
                if may_requeue_existing and not stop_initiated:
                    may_requeue_existing = False
                    job_id = None
                    continue
                raise OperationStopped("remote transcription was cancelled")
            if remote_status == "failed":
                failure_code = (
                    str(status_payload["failure_code"])
                    if status_payload.get("failure_code") is not None
                    else None
                )
                retryable = _optional_bool(status_payload.get("retryable"))
                if (
                    may_requeue_existing
                    and (
                        retryable is True
                        or (
                            retryable is None
                            and failure_code == "service_restarted"
                        )
                    )
                ):
                    may_requeue_existing = False
                    job_id = None
                    continue
                raise RemoteTranscriptionFailed(
                    "transcription job failed: "
                    f"{status_payload.get('error', 'unknown remote error')}",
                    failure_code=failure_code,
                    retryable=retryable,
                    failure_scope=_optional_failure_scope(
                        status_payload.get("failure_scope")
                    ),
                )

        response = self.request(
            "GET",
            f"{self.base_url}/v1/transcriptions/{job_id}/result",
            headers=self.headers,
            metric_operation="result",
        )
        if response.status_code != 200:
            if response.status_code in {401, 403}:
                raise RemoteTranscriptionFailed(
                    "transcription API authentication failed",
                    failure_code="auth_required",
                    retryable=False,
                    failure_scope="configuration",
                )
            raise ExternalServiceError(
                "transcription result request failed: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise ExternalServiceError(
                "transcription API returned invalid result JSON"
            ) from error
        try:
            validate_transcript(payload)
        except ValueError as error:
            raise RemoteTranscriptionFailed(
                "transcription API returned an invalid transcript",
                failure_code="model_output_invalid",
                retryable=False,
                failure_scope="job",
            ) from error
        return payload

    def cancel_job(self, job_id: str) -> Mapping[str, Any]:
        response = self.request(
            "POST",
            f"{self.base_url}/v1/transcriptions/{job_id}/cancel",
            headers=self.headers,
            metric_operation="cancel",
        )
        if response.status_code != 200:
            raise ExternalServiceError(
                "transcription cancellation failed: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise ExternalServiceError(
                "transcription API returned invalid cancellation JSON"
            ) from error
        if not isinstance(payload, Mapping) or not isinstance(
            payload.get("status"), str
        ):
            raise ExternalServiceError(
                "transcription API returned an invalid cancellation response"
            )
        return payload

    def cancel_job_and_wait(self, job_id: str) -> Mapping[str, Any]:
        payload = self.cancel_job(job_id)
        remote_status = str(payload["status"])
        if remote_status in {"cancelled", "completed", "failed"}:
            return payload
        if remote_status not in {"cancel_requested", "queued", "running"}:
            raise ExternalServiceError(
                "transcription cancellation returned unknown status "
                f"{remote_status}"
            )
        return self._wait_for_terminal_status(
            job_id,
            on_progress=None,
            should_stop=None,
        )

    def _wait_for_terminal_status(
        self,
        job_id: str,
        *,
        on_progress: Callable[[Mapping[str, Any]], None] | None,
        should_stop: Callable[[], bool] | None,
    ) -> Mapping[str, Any]:
        last_progress: tuple[int, int, int, int, bool] | None = None
        last_stage_progress: tuple[str, int, int] | None = None
        for status_payload in self._status_events(
            job_id,
            should_stop=should_stop,
        ):
            try:
                remote_status = str(status_payload["status"])
            except (KeyError, TypeError, ValueError) as error:
                raise ExternalServiceError(
                    "transcription API returned an invalid status event"
                ) from error
            if remote_status not in {
                "cancel_requested",
                "cancelled",
                "queued",
                "running",
                "completed",
                "failed",
            }:
                raise ExternalServiceError(
                    f"transcription job returned unknown status {remote_status}"
                )
            progress_update: dict[str, Any] = {}
            progress = status_payload.get("chunk_progress")
            if isinstance(progress, Mapping):
                try:
                    current_progress = (
                        int(progress["created"]),
                        int(progress["completed"]),
                        int(progress["in_progress"]),
                        int(progress.get("report_every", 10)),
                        remote_status == "completed",
                    )
                except (KeyError, TypeError, ValueError):
                    current_progress = None
                if current_progress is not None and (
                    current_progress[0] < 0
                    or current_progress[1] < 0
                    or current_progress[1] > current_progress[0]
                    or current_progress[2]
                    != current_progress[0] - current_progress[1]
                    or current_progress[3] not in {10, 100}
                ):
                    current_progress = None
                if (
                    current_progress is not None
                    and current_progress != last_progress
                    and any(current_progress)
                ):
                    last_progress = current_progress
                    progress_update.update(
                        {
                            "created": current_progress[0],
                            "completed": current_progress[1],
                            "in_progress": current_progress[2],
                            "report_every": current_progress[3],
                            "final": current_progress[4],
                        }
                    )
            stage_payload = status_payload.get("stage_progress")
            if isinstance(stage_payload, Mapping):
                try:
                    current_stage_progress = parse_stage_progress(stage_payload)
                except ValueError:
                    current_stage_progress = None
                if (
                    current_stage_progress is not None
                    and current_stage_progress != last_stage_progress
                ):
                    last_stage_progress = current_stage_progress
                    progress_update.update(
                        {
                            "stage": current_stage_progress[0],
                            "stage_index": current_stage_progress[1],
                            "stage_total": current_stage_progress[2],
                        }
                    )
            if on_progress is not None and progress_update:
                on_progress(progress_update)
            if remote_status in {"cancelled", "completed", "failed"}:
                return status_payload
        raise ExternalServiceError(
            "transcription event stream ended before a terminal status"
        )

    def _status_events(
        self,
        job_id: str,
        *,
        should_stop: Callable[[], bool] | None,
    ) -> Iterator[Mapping[str, Any]]:
        last_error: BaseException | None = None
        for attempt in range(1, self.attempts + 1):
            if should_stop is not None and should_stop():
                raise OperationStopped("transcription stop requested")
            response = self.request(
                "GET",
                f"{self.base_url}/v1/transcriptions/{job_id}/events",
                headers={**self.headers, "Accept": "text/event-stream"},
                stream=True,
                metric_operation="status_stream",
            )
            if response.status_code != 200:
                try:
                    detail = _safe_error(response)
                finally:
                    response.close()
                if response.status_code == 404:
                    raise RemoteTranscriptionNotFound(
                        "remote transcription job was not found"
                    )
                if response.status_code in {401, 403}:
                    raise RemoteTranscriptionFailed(
                        "transcription API authentication failed",
                        failure_code="auth_required",
                        retryable=False,
                        failure_scope="configuration",
                    )
                raise ExternalServiceError(
                    "transcription status request failed: "
                    f"HTTP {response.status_code}: {detail}"
                )
            data_lines: list[str] = []
            stream_started = time.monotonic()
            stream_error: BaseException | None = None
            try:
                for raw_line in response.iter_lines(
                    chunk_size=1,
                    decode_unicode=True,
                ):
                    if should_stop is not None and should_stop():
                        raise OperationStopped("transcription stop requested")
                    line = (
                        raw_line.decode("utf-8", errors="replace")
                        if isinstance(raw_line, bytes)
                        else str(raw_line)
                    )
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                        continue
                    if line or not data_lines:
                        continue
                    try:
                        payload = json.loads("\n".join(data_lines))
                    except (TypeError, ValueError, json.JSONDecodeError) as error:
                        raise ExternalServiceError(
                            "transcription API returned an invalid status event"
                        ) from error
                    data_lines.clear()
                    if not isinstance(payload, Mapping):
                        raise ExternalServiceError(
                            "transcription status event must be an object"
                        )
                    yield payload
                    if str(payload.get("status", "")) in {
                        "cancelled",
                        "completed",
                        "failed",
                    }:
                        return
            except requests.RequestException as error:
                last_error = error
                stream_error = error
            finally:
                response.close()
            self._observe_request(
                operation="status_stream_disconnect",
                outcome=(
                    "retry" if attempt < self.attempts else "exhausted"
                ),
                attempt=attempt,
                elapsed_seconds=time.monotonic() - stream_started,
                error_type=(
                    stream_error.__class__.__name__
                    if stream_error is not None
                    else "StreamEnded"
                ),
            )
            if attempt < self.attempts:
                delay = float(2 ** (attempt - 1))
                LOGGER.warning(
                    "transcription event stream disconnected; reconnecting "
                    "in %.0fs (%d/%d)",
                    delay,
                    attempt,
                    self.attempts,
                )
                time.sleep(delay)
        raise ExternalServiceError(
            "transcription event stream disconnected before completion"
        ) from last_error

    def _submit(
        self,
        audio_path: Path,
        *,
        options: Mapping[str, Any],
        idempotency_key: str,
    ) -> str:
        try:
            from requests_toolbelt.multipart.encoder import MultipartEncoder
        except ImportError as error:
            raise RuntimeError(
                "requests-toolbelt is required for streaming WAV uploads"
            ) from error

        response: requests.Response | None = None
        last_error: requests.RequestException | None = None
        transient_statuses = {408, 429, 500, 502, 503, 504}
        for attempt in range(1, self.attempts + 1):
            response = None
            started = time.monotonic()
            try:
                with audio_path.open("rb") as audio_stream:
                    multipart = MultipartEncoder(
                        fields={
                            "audio": (
                                audio_path.name,
                                audio_stream,
                                "audio/wav",
                            ),
                            "options": json.dumps(dict(options), sort_keys=True),
                        }
                    )
                    headers = {
                        **self.headers,
                        "Content-Type": multipart.content_type,
                        "Idempotency-Key": idempotency_key,
                    }
                    response = self.session.request(
                        "POST",
                        f"{self.base_url}/v1/transcriptions",
                        headers=headers,
                        data=multipart,
                        timeout=self.timeout,
                    )
            except requests.RequestException as error:
                last_error = error
                self._observe_request(
                    operation="submit",
                    outcome=(
                        "retry" if attempt < self.attempts else "exhausted"
                    ),
                    attempt=attempt,
                    elapsed_seconds=time.monotonic() - started,
                    error_type=error.__class__.__name__,
                )
            if response is not None:
                retrying = (
                    response.status_code in transient_statuses
                    and attempt < self.attempts
                )
                if 200 <= response.status_code < 400:
                    outcome = "success"
                elif retrying:
                    outcome = "retry"
                elif response.status_code in transient_statuses:
                    outcome = "exhausted"
                else:
                    outcome = "http_error"
                self._observe_request(
                    operation="submit",
                    outcome=outcome,
                    attempt=attempt,
                    elapsed_seconds=time.monotonic() - started,
                    status_code=response.status_code,
                )
                if not retrying:
                    break
                response.close()
            if attempt < self.attempts:
                delay = float(2 ** (attempt - 1))
                LOGGER.warning(
                    "WAV upload failed; retrying in %.0fs (%d/%d)",
                    delay,
                    attempt,
                    self.attempts,
                )
                time.sleep(delay)
        if response is None:
            raise ExternalServiceError(
                "transcription API is unavailable after "
                f"{self.attempts} upload attempts: {last_error}"
            ) from last_error
        if response.status_code != 202:
            if response.status_code in {400, 413, 422}:
                raise RemoteTranscriptionFailed(
                    "transcription request was rejected: "
                    f"HTTP {response.status_code}: {_safe_error(response)}",
                    failure_code="invalid_input",
                    retryable=False,
                    failure_scope="job",
                )
            if response.status_code in {401, 403}:
                raise RemoteTranscriptionFailed(
                    "transcription API authentication failed",
                    failure_code="auth_required",
                    retryable=False,
                    failure_scope="configuration",
                )
            raise ExternalServiceError(
                "transcription submission failed: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            return str(response.json()["id"])
        except (KeyError, TypeError, ValueError) as error:
            raise ExternalServiceError(
                "transcription API returned an invalid job response"
            ) from error


def batch_segments(
    segments: Sequence[Mapping[str, Any]],
    *,
    max_segments: int,
    max_characters: int,
) -> list[list[Mapping[str, Any]]]:
    if max_segments < 1 or max_characters < 1:
        raise ValueError("translation batch limits must be positive")
    batches: list[list[Mapping[str, Any]]] = []
    current: list[Mapping[str, Any]] = []
    current_characters = 0
    for segment in segments:
        characters = len(str(segment["text"]))
        if current and (
            len(current) >= max_segments
            or current_characters + characters > max_characters
        ):
            batches.append(current)
            current = []
            current_characters = 0
        current.append(segment)
        current_characters += characters
    if current:
        batches.append(current)
    return batches


def normalize_translation_response(
    items: Any,
    expected_ids: Sequence[str],
) -> list[dict[str, str]]:
    """Accept reordered IDs, but reject missing, duplicate, or unrelated IDs."""
    if not isinstance(items, list):
        raise TranslationResponseIDError(
            "translation response must contain a translations list"
        )

    received: dict[str, str] = {}
    duplicate_ids: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise TranslationResponseIDError(
                f"translation item {index} must be an object"
            )
        segment_id = str(item.get("id", "")).strip()
        text = str(item.get("text", "")).strip()
        if not segment_id or not text:
            raise TranslationResponseIDError(
                f"translation item {index} has an empty id or text"
            )
        if segment_id in received:
            duplicate_ids.add(segment_id)
        received[segment_id] = text

    expected = list(expected_ids)
    if len(expected) == 1 and len(items) == 1 and not duplicate_ids:
        return [{"id": expected[0], "text": next(iter(received.values()))}]

    expected_set = set(expected)
    received_set = set(received)
    missing = [segment_id for segment_id in expected if segment_id not in received]
    unexpected = sorted(received_set - expected_set)
    if missing or unexpected or duplicate_ids:
        details = []
        if missing:
            details.append(f"missing={missing[:5]}")
        if unexpected:
            details.append(f"unexpected={unexpected[:5]}")
        if duplicate_ids:
            details.append(f"duplicate={sorted(duplicate_ids)[:5]}")
        raise TranslationResponseIDError(
            "translation response ids do not match the request"
            + (f" ({', '.join(details)})" if details else "")
        )
    return [
        {"id": segment_id, "text": received[segment_id]}
        for segment_id in expected
    ]


def list_openai_compatible_models(
    base_url: str,
    token: str,
    *,
    attempts: int = 1,
    request_observer: RequestObserver | None = None,
) -> list[str]:
    """Return model identifiers exposed by an OpenAI-compatible server."""
    client = RetryingJSONClient(
        token=token,
        read_timeout=30.0,
        attempts=attempts,
        service_name="translation_lm",
        request_observer=request_observer,
    )
    response = client.request(
        "GET",
        f"{base_url.rstrip('/')}/models",
        headers=client.headers,
        metric_operation="models",
    )
    if response.status_code != 200:
        raise ExternalServiceError(
            "OpenAI-compatible model lookup failed: "
            f"HTTP {response.status_code}: {_safe_error(response)}"
        )
    try:
        data = response.json()["data"]
    except (KeyError, TypeError, ValueError) as error:
        raise ExternalServiceError(
            "OpenAI-compatible server returned an invalid model list"
        ) from error
    if not isinstance(data, list):
        raise ExternalServiceError(
            "OpenAI-compatible server returned an invalid model list"
        )

    model_ids: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(data):
        if not isinstance(item, Mapping):
            raise ExternalServiceError(
                f"model list item {index} must be an object"
            )
        model_id = str(item.get("id", "")).strip()
        if not model_id:
            raise ExternalServiceError(
                f"model list item {index} has an empty id"
            )
        if model_id not in seen:
            seen.add(model_id)
            model_ids.append(model_id)
    return sorted(model_ids, key=str.casefold)


def _venice_completion_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    adapted = dict(payload)
    adapted.pop("reasoning_effort", None)
    adapted["venice_parameters"] = {
        "include_venice_system_prompt": False,
        "strip_thinking_response": True,
    }
    return adapted


def _venice_models(client: RetryingJSONClient) -> list[str]:
    root = EXTERNAL_MODEL_DEFAULT_URLS["venice"]

    def get_data(path: str, operation: str, **kwargs: Any) -> Any:
        response = client.request(
            "GET", f"{root}/{path}", headers=client.headers,
            metric_operation=operation, **kwargs,
        )
        try:
            if response.status_code != 200:
                label = "API 키 점검" if operation == "authentication" else "모델 조회"
                raise ExternalServiceError(f"Venice {label} 실패 (HTTP {response.status_code})")
            return response.json()["data"]
        except (KeyError, TypeError, ValueError) as error:
            raise ExternalServiceError("Venice API의 응답 형식이 올바르지 않습니다.") from error
        finally:
            response.close()

    # The catalog alone does not establish that this key can run inference.
    access = get_data("api_keys/rate_limits", "authentication")
    if not isinstance(access, Mapping) or access.get("accessPermitted") is not True:
        raise ExternalServiceError("Venice API 이용 권한과 키 상태를 확인하세요.")
    models = get_data("models", "models", params={"type": "text"})
    if not isinstance(models, list):
        raise ExternalServiceError("Venice 모델 목록 형식이 올바르지 않습니다.")
    supported = set()
    for model in models:
        if not isinstance(model, Mapping) or model.get("type") != "text":
            continue
        spec = model.get("model_spec")
        capabilities = spec.get("capabilities") if isinstance(spec, Mapping) else None
        if (
            not isinstance(capabilities, Mapping)
            or capabilities.get("supportsResponseSchema") is not True
            or capabilities.get("supportsE2EE") is True
        ):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id.strip():
            supported.add(model_id.strip())
    return sorted(supported, key=str.casefold)


def _openrouter_completion_payload(
    payload: Mapping[str, Any], model: str,
    *, upstream_provider: str | None = None, session_id: str | None = None,
    zdr: bool = False,
) -> dict[str, Any]:
    """Preserve native system instructions and require structured-output routing."""
    adapted = dict(payload)
    adapted["model"] = model
    adapted["provider"] = {"require_parameters": True}
    if zdr:
        adapted["provider"]["zdr"] = True
    if upstream_provider:
        adapted["provider"].update({
            "only": [upstream_provider], "allow_fallbacks": False,
        })
    if session_id:
        adapted["session_id"] = session_id
    # Do not force thinking off on models that require reasoning. Use the
    # gateway's normalized controls for the four verified model families.
    adapted.pop("reasoning_effort", None)
    if model.casefold().startswith((
        "deepseek/deepseek-v4", "qwen/qwen3.8", "z-ai/glm-5.3", "moonshotai/kimi-k3",
    )):
        adapted["reasoning"] = {"effort": "low", "exclude": True}
    return adapted


class ExternalStructuredCompletionClient(RetryingJSONClient):
    """Run one user-selected structured generation on an external provider."""

    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        credential: str,
        model: str,
        region: str = "",
        request_observer: RequestObserver | None = None,
        upstream_provider: str | None = None,
        zdr: bool = False,
    ) -> None:
        if provider != "bedrock" and provider not in EXTERNAL_MODEL_DEFAULT_URLS:
            raise ValueError("지원하지 않는 외부 모델 제공자입니다.")
        if not credential.strip():
            raise ValueError("외부 모델 credential이 필요합니다.")
        if not model.strip():
            raise ValueError("외부 모델을 선택하세요.")
        normalized_region = region.strip().lower()
        if provider == "bedrock" and not normalized_region:
            raise ValueError("Amazon Bedrock 리전을 입력하세요.")
        super().__init__(
            token=credential,
            read_timeout=300.0,
            attempts=1,
            service_name=f"external_model_{provider}",
            request_observer=request_observer,
        )
        self.provider = provider
        self.base_url = EXTERNAL_MODEL_DEFAULT_URLS.get(provider, "")
        self.model = model.strip()
        self.region = normalized_region
        if (upstream_provider or zdr) and provider != "openrouter":
            raise ValueError("추론 제공자 고정과 ZDR은 OpenRouter에서만 사용할 수 있습니다.")
        self.upstream_provider = upstream_provider
        self.zdr = zdr
        self.exchange_observer: RequestObserver | None = None

    def complete(self, request_payload: Mapping[str, Any]) -> Any:
        """Return the decoded object requested by a JSON-schema completion."""

        if self.provider == "bedrock":
            return self._complete_bedrock(request_payload)
        payload = {
            key: value
            for key, value in request_payload.items()
            if key in {"temperature", "max_tokens", "messages", "response_format"}
        }
        payload["model"] = self.model
        if self.provider == "openrouter":
            payload = _openrouter_completion_payload(
                payload, self.model, upstream_provider=self.upstream_provider, zdr=self.zdr,
            )
        elif self.provider == "venice":
            payload = _venice_completion_payload(payload)
        if self.exchange_observer is not None:
            self.exchange_observer({"provider_request": payload})
        response = self.request(
            "POST",
            f"{self.base_url}/chat/completions",
            headers={**self.headers, "Content-Type": "application/json"},
            json=payload,
            metric_operation="structured_completion",
        )
        try:
            if self.exchange_observer is not None:
                self.exchange_observer({
                    "http_status": response.status_code,
                    "raw_response": response.text.replace(self.token, "[redacted]"),
                })
            if response.status_code != 200:
                raise ExternalServiceError(
                    f"{self.provider} 구조화 생성 실패: "
                    f"HTTP {response.status_code}: {_safe_error(response)}"
                )
            choice = response.json()["choices"][0]
            if str(choice.get("finish_reason", "")).lower() == "length":
                raise ExternalServiceError(
                    "외부 모델의 구조화 생성 출력 한도를 초과했습니다."
                )
            content = choice["message"]["content"]
            return json.loads(content) if isinstance(content, str) else content
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ExternalServiceError(
                f"{self.provider} 구조화 생성 응답이 올바르지 않습니다."
            ) from error
        finally:
            response.close()

    def _complete_bedrock(self, request_payload: Mapping[str, Any]) -> Any:
        try:
            messages = request_payload["messages"]
            system_prompt = next(
                str(message["content"])
                for message in messages
                if message.get("role") == "system"
            )
            user_prompt = next(
                str(message["content"])
                for message in messages
                if message.get("role") == "user"
            )
            json_schema = request_payload["response_format"]["json_schema"]
            schema_name = str(json_schema["name"])
            schema = json_schema["schema"]
            max_tokens = int(request_payload.get("max_tokens", 8192))
        except (KeyError, StopIteration, TypeError, ValueError) as error:
            raise ValueError("외부 구조화 생성 요청 형식이 올바르지 않습니다.") from error
        model_path = quote(self.model, safe="")
        response = self.request(
            "POST",
            (
                f"https://bedrock-runtime.{self.region}.amazonaws.com/"
                f"model/{model_path}/converse"
            ),
            headers={**self.headers, "Content-Type": "application/json"},
            json={
                "system": [{"text": system_prompt}],
                "messages": [
                    {"role": "user", "content": [{"text": user_prompt}]}
                ],
                "inferenceConfig": {
                    "temperature": float(request_payload.get("temperature", 0)),
                    "maxTokens": max_tokens,
                },
                "outputConfig": {
                    "textFormat": {
                        "type": "json_schema",
                        "structure": {
                            "jsonSchema": {
                                "name": schema_name,
                                "schema": json.dumps(
                                    schema,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            }
                        },
                    }
                },
            },
            metric_operation="structured_completion",
        )
        try:
            if response.status_code != 200:
                raise ExternalServiceError(
                    "Amazon Bedrock 구조화 생성 실패: "
                    f"HTTP {response.status_code}: {_safe_error(response)}"
                )
            blocks = response.json()["output"]["message"]["content"]
            content = next(
                block["text"]
                for block in blocks
                if isinstance(block, Mapping) and "text" in block
            )
            return json.loads(content) if isinstance(content, str) else content
        except (KeyError, StopIteration, TypeError, ValueError) as error:
            raise ExternalServiceError(
                "Amazon Bedrock 구조화 생성 응답이 올바르지 않습니다."
            ) from error
        finally:
            response.close()


def list_openrouter_providers(
    model: str, *, credential: str, request_observer: RequestObserver | None = None,
) -> list[dict[str, Any]]:
    """Join endpoint tags with OpenRouter's ZDR preview for this exact model."""
    parts = model.split("/")
    if len(parts) != 2 or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("제공 업체를 조회할 OpenRouter 모델 ID를 확인하세요.")
    client = RetryingJSONClient(
        token=credential, read_timeout=15.0, attempts=1,
        service_name="external_model_openrouter", request_observer=request_observer,
    )

    def fetch(path: str, operation: str) -> list[Mapping[str, Any]]:
        response = client.request(
            "GET", f"{EXTERNAL_MODEL_DEFAULT_URLS['openrouter']}/{path}",
            headers=client.headers, metric_operation=operation,
        )
        try:
            if response.status_code != 200:
                raise ExternalServiceError(
                    f"OpenRouter 제공 업체 조회 실패 (HTTP {response.status_code})"
                )
            data = response.json()["data"]
            items = data["endpoints"] if operation == "providers" else data
            if not isinstance(items, list):
                raise ValueError("expected endpoint list")
            return [item for item in items if isinstance(item, Mapping)]
        except (KeyError, TypeError, ValueError) as error:
            raise ExternalServiceError("OpenRouter 제공 업체 목록 형식이 올바르지 않습니다.") from error
        finally:
            response.close()

    model_path = "/".join(quote(part, safe=":") for part in parts)
    endpoints = fetch(f"models/{model_path}/endpoints", "providers")
    try:
        preview = {
            item["tag"]: item.get("safety_retention") is True
            for item in fetch("endpoints/zdr", "zdr_endpoints")
            if item.get("model_id") == model and isinstance(item.get("tag"), str)
        }
    except ExternalServiceError:
        # Metadata is advisory. The gateway still enforces provider.zdr.
        preview = None

    providers: dict[str, dict[str, Any]] = {}
    for endpoint in endpoints:
        tag = endpoint.get("tag")
        if not isinstance(tag, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._/-]{0,127}", tag):
            continue
        parameters = endpoint.get("supported_parameters")
        if isinstance(parameters, list) and "structured_outputs" not in parameters:
            continue
        providers[tag] = {
            "tag": tag,
            "name": str(endpoint.get("provider_name") or tag),
            "zdr": tag in preview if preview is not None else None,
            "safety_retention": bool(preview and preview.get(tag)),
        }
    return sorted(providers.values(), key=lambda row: (row["name"].casefold(), row["tag"]))


def list_external_models(
    *,
    provider: str,
    base_url: str,
    credential: str,
    region: str = "",
    request_observer: RequestObserver | None = None,
) -> list[str]:
    """Authenticate an external model profile and return usable model IDs."""

    if provider != "bedrock" and provider not in EXTERNAL_MODEL_DEFAULT_URLS:
        raise ValueError("지원하지 않는 외부 모델 제공자입니다.")
    if not credential.strip():
        raise ValueError("API 키 또는 credential을 입력하세요.")
    client = RetryingJSONClient(
        token=credential,
        read_timeout=30.0,
        attempts=1,
        service_name=f"external_model_{provider}",
        request_observer=request_observer,
    )
    if provider == "openrouter":
        root = EXTERNAL_MODEL_DEFAULT_URLS[provider]
        authentication = client.request(
            "GET",
            f"{root}/key",
            headers=client.headers,
            metric_operation="authentication",
        )
        if authentication.status_code != 200:
            raise ExternalServiceError(
                "OpenRouter 인증 실패: "
                f"HTTP {authentication.status_code}: "
                f"{_safe_error(authentication)}"
            )
        return list_openai_compatible_models(
            root,
            credential,
            attempts=1,
            request_observer=request_observer,
        )
    if provider == "venice":
        return _venice_models(client)

    normalized_region = region.strip().lower()
    if not normalized_region:
        raise ValueError("Amazon Bedrock 리전을 입력하세요.")
    response = client.request(
        "GET",
        f"https://bedrock.{normalized_region}.amazonaws.com/foundation-models",
        headers=client.headers,
        params={"byOutputModality": "TEXT"},
        metric_operation="models",
    )
    if response.status_code != 200:
        raise ExternalServiceError(
            "Amazon Bedrock 인증 또는 모델 조회 실패: "
            f"HTTP {response.status_code}: {_safe_error(response)}"
        )
    try:
        summaries = response.json()["modelSummaries"]
    except (KeyError, TypeError, ValueError) as error:
        raise ExternalServiceError(
            "Amazon Bedrock가 올바르지 않은 모델 목록을 반환했습니다."
        ) from error
    if not isinstance(summaries, list):
        raise ExternalServiceError(
            "Amazon Bedrock가 올바르지 않은 모델 목록을 반환했습니다."
        )
    model_ids: set[str] = set()
    for item in summaries:
        if not isinstance(item, Mapping):
            continue
        lifecycle = item.get("modelLifecycle")
        status = (
            str(lifecycle.get("status", "ACTIVE"))
            if isinstance(lifecycle, Mapping)
            else "ACTIVE"
        )
        model_id = str(item.get("modelId", "")).strip()
        if model_id and status == "ACTIVE":
            model_ids.add(model_id)
    return sorted(model_ids, key=str.casefold)


class SubtitleValidationClient(RetryingJSONClient):
    """Run one explicit structured subtitle review against a configured model."""

    def __init__(
        self,
        base_url: str,
        token: str,
        model: str,
        *,
        provider: str = "openai_compatible",
        region: str = "",
        request_observer: RequestObserver | None = None,
    ) -> None:
        super().__init__(
            token=token,
            read_timeout=180.0,
            attempts=1,
            service_name="subtitle_validator",
            request_observer=request_observer,
        )
        if not model.strip():
            raise ValueError("subtitle validator model name is required")
        if provider not in {"openrouter", "bedrock", "openai_compatible"}:
            raise ValueError("unsupported subtitle validator provider")
        if provider == "bedrock" and not region.strip():
            raise ValueError("subtitle validator Bedrock region is required")
        self.base_url = (
            "https://openrouter.ai/api/v1"
            if provider == "openrouter"
            else base_url.rstrip("/")
        )
        self.model = model.strip()
        self.provider = provider
        self.region = region.strip()

    def validate(self, comparison: Mapping[str, Any]) -> dict[str, Any]:
        finding_schema = {
            "type": "object",
            "properties": {
                "reference_index": {"type": "integer"},
                "category": {
                    "type": "string",
                    "enum": [
                        "omission",
                        "meaning",
                        "naturalness",
                        "timing",
                        "other",
                    ],
                },
                "message": {"type": "string"},
            },
            "required": ["reference_index", "category", "message"],
            "additionalProperties": False,
        }
        schema = {
            "type": "object",
            "properties": {
                "severity": {
                    "type": "string",
                    "enum": ["pass", "review", "fail"],
                },
                "summary": {"type": "string"},
                "findings": {
                    "type": "array",
                    "items": finding_schema,
                },
            },
            "required": ["severity", "summary", "findings"],
            "additionalProperties": False,
        }
        system_prompt = (
            "외부 자막을 한국어 기준 자막으로 보고 생성 자막을 검수하라. "
            "의미 누락, 오역, 부자연스러운 표현, 타이밍 문제만 지적하고 "
            "문체 차이만으로 실패 판정하지 마라. 결과는 한국어로 작성하라."
        )
        if self.provider == "bedrock":
            return self._validate_bedrock(
                comparison,
                schema=schema,
                system_prompt=system_prompt,
            )
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt,
                },
                {
                    "role": "user",
                    "content": json.dumps(comparison, ensure_ascii=False),
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "subtitle_validation",
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if self.provider == "openrouter":
            payload["provider"] = {"require_parameters": True}
        response = self.request(
            "POST",
            f"{self.base_url}/chat/completions",
            headers={**self.headers, "Content-Type": "application/json"},
            json=payload,
            metric_operation="validation",
        )
        if response.status_code != 200:
            raise ExternalServiceError(
                f"{self.provider} subtitle validation failed: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            content = response.json()["choices"][0]["message"]["content"]
            result = json.loads(content) if isinstance(content, str) else content
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ExternalServiceError(
                f"{self.provider} subtitle validator returned invalid JSON"
            ) from error
        return _normalize_subtitle_validation(result)

    def _validate_bedrock(
        self,
        comparison: Mapping[str, Any],
        *,
        schema: Mapping[str, Any],
        system_prompt: str,
    ) -> dict[str, Any]:
        model_path = quote(self.model, safe="")
        response = self.request(
            "POST",
            (
                f"https://bedrock-runtime.{self.region}.amazonaws.com/"
                f"model/{model_path}/converse"
            ),
            headers={**self.headers, "Content-Type": "application/json"},
            json={
                "system": [{"text": system_prompt}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "text": json.dumps(
                                    comparison,
                                    ensure_ascii=False,
                                )
                            }
                        ],
                    }
                ],
                "inferenceConfig": {"temperature": 0, "maxTokens": 4096},
                "outputConfig": {
                    "textFormat": {
                        "type": "json_schema",
                        "structure": {
                            "jsonSchema": {
                                "name": "subtitle_validation",
                                "schema": json.dumps(
                                    schema,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            }
                        },
                    }
                },
            },
            metric_operation="validation",
        )
        if response.status_code != 200:
            raise ExternalServiceError(
                "bedrock subtitle validation failed: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            blocks = response.json()["output"]["message"]["content"]
            content = next(
                block["text"]
                for block in blocks
                if isinstance(block, Mapping) and "text" in block
            )
            result = json.loads(content) if isinstance(content, str) else content
        except (KeyError, StopIteration, TypeError, ValueError) as error:
            raise ExternalServiceError(
                "bedrock subtitle validator returned invalid JSON"
            ) from error
        return _normalize_subtitle_validation(result)


def _normalize_subtitle_validation(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ExternalServiceError("subtitle validation result must be an object")
    severity = str(value.get("severity", ""))
    summary = str(value.get("summary", "")).strip()
    findings = value.get("findings")
    if severity not in {"pass", "review", "fail"} or not summary:
        raise ExternalServiceError("subtitle validation summary is invalid")
    if not isinstance(findings, list) or len(findings) > 100:
        raise ExternalServiceError("subtitle validation findings are invalid")
    normalized: list[dict[str, Any]] = []
    for item in findings:
        if not isinstance(item, Mapping):
            raise ExternalServiceError("subtitle validation finding is invalid")
        reference_index = item.get("reference_index")
        category = str(item.get("category", ""))
        message = str(item.get("message", "")).strip()
        if (
            not isinstance(reference_index, int)
            or reference_index < 0
            or category
            not in {"omission", "meaning", "naturalness", "timing", "other"}
            or not message
        ):
            raise ExternalServiceError("subtitle validation finding is invalid")
        normalized.append(
            {
                "reference_index": reference_index,
                "category": category,
                "category_label": {
                    "omission": "누락",
                    "meaning": "의미 차이",
                    "naturalness": "자연스러움",
                    "timing": "타이밍",
                    "other": "기타",
                }[category],
                "message": message[:2000],
            }
        )
    return {
        "severity": severity,
        "severity_label": {
            "pass": "통과",
            "review": "검토 필요",
            "fail": "실패",
        }[severity],
        "summary": summary[:4000],
        "findings": normalized,
    }


class OpenAICompatibleClient(RetryingJSONClient):
    def __init__(
        self,
        base_url: str,
        token: str,
        model: str,
        *,
        max_segments: int = 30,
        max_characters: int = 6000,
        max_output_tokens: int = 4096,
        attempts: int = 3,
        request_limiter: RequestConcurrencyLimiter | None = None,
        request_observer: RequestObserver | None = None,
        completion_request: (
            Callable[[str, str, Mapping[str, Any]], requests.Response] | None
        ) = None,
        provider: str = "openai_compatible",
        upstream_provider: str | None = None,
        zdr: bool = False,
        session_id: str | None = None,
        completion_observer: RequestObserver | None = None,
    ) -> None:
        super().__init__(
            token=token,
            read_timeout=600.0,
            attempts=attempts,
            request_limiter=request_limiter,
            service_name="translation_lm",
            request_observer=request_observer,
        )
        if not model.strip() and completion_request is None:
            raise ValueError("OpenAI-compatible model name is required")
        self.base_url = base_url.rstrip("/")
        self.model = model.strip()
        self.provider = provider
        self.upstream_provider = upstream_provider
        self.zdr = zdr
        self.session_id = session_id
        self.completion_observer = completion_observer
        self.completion_request = completion_request
        self.max_segments = max_segments
        self.max_characters = max_characters
        if max_output_tokens < 1:
            raise ValueError("translation output token limit must be positive")
        self.max_output_tokens = max_output_tokens
        self.translation_execution_mode = "live"

    def translate(
        self,
        segments: Sequence[Mapping[str, Any]],
        *,
        system_prompt: str = KOREAN_JAV_DRAFT_PROMPT,
        review_prompt: str = "",
        review_rounds: int = 0,
        draft_pass: bool = True,
        draft_translations: Mapping[str, str] | None = None,
        comparison_translations: Mapping[str, str] | None = None,
        existing: Mapping[str, str] | None = None,
        on_batch: Callable[[list[dict[str, str]]], None] | None = None,
        on_batch_started: Callable[[int, list[str]], None] | None = None,
        on_logical_batch: (
            Callable[[int, list[dict[str, str]]], None] | None
        ) = None,
        on_batch_failed: (
            Callable[[int, list[str], str], None] | None
        ) = None,
        on_progress: Callable[[int, int], None] | None = None,
        should_pause: Callable[[], bool] | None = None,
        should_defer: Callable[[], bool] | None = None,
        on_review_warning: Callable[[str], None] | None = None,
        max_workers: int = 1,
        execution_mode: str = "live",
    ) -> list[dict[str, str]]:
        if draft_pass and not system_prompt.strip():
            raise ValueError("translation system prompt is required")
        if not 0 <= review_rounds <= 2:
            raise ValueError("review_rounds must be between 0 and 2")
        if review_rounds and not review_prompt.strip():
            raise ValueError("translation review prompt is required")
        if max_workers < 1:
            raise ValueError("translation max_workers must be at least 1")
        if execution_mode not in {"live", "batch"}:
            raise ValueError("translation execution_mode must be live or batch")
        self.translation_execution_mode = execution_mode
        expected_ids = [str(segment["id"]) for segment in segments]
        expected_set = set(expected_ids)
        source_drafts = {
            str(segment_id): str(text).strip()
            for segment_id, text in (draft_translations or {}).items()
            if str(segment_id) in expected_set and str(text).strip()
        }
        source_comparisons = {
            str(segment_id): str(text).strip()
            for segment_id, text in (comparison_translations or {}).items()
            if str(segment_id) in expected_set and str(text).strip()
        }
        if not draft_pass:
            if review_rounds < 1:
                raise ValueError(
                    "existing-draft review requires at least one review round"
                )
            missing_draft_ids = expected_set - set(source_drafts)
            if missing_draft_ids:
                raise ValueError(
                    "existing-draft review requires a complete draft"
                )
            if comparison_translations is not None:
                missing_comparison_ids = expected_set - set(
                    source_comparisons
                )
                if missing_comparison_ids:
                    raise ValueError(
                        "comparison review requires a complete prior draft"
                    )
        known = {
            str(segment_id): str(text).strip()
            for segment_id, text in (existing or {}).items()
            if str(segment_id) in expected_set and str(text).strip()
        }
        ignored_existing = {
            str(segment_id) for segment_id in (existing or {})
        } - expected_set
        if ignored_existing:
            LOGGER.warning(
                "ignored %d stale translation checkpoint id(s)",
                len(ignored_existing),
            )

        pending = [
            segment for segment in segments if str(segment["id"]) not in known
        ]
        batches = batch_segments(
            pending,
            max_segments=self.max_segments,
            max_characters=self.max_characters,
        )
        if on_progress is not None:
            on_progress(0, len(batches))
        completed_batches = 0

        def accept_batch(
            batch_index: int,
            translated: list[dict[str, str]],
            review_warning: str | None,
        ) -> None:
            nonlocal completed_batches
            if review_warning is not None and on_review_warning is not None:
                on_review_warning(review_warning)
            if on_logical_batch is not None:
                on_logical_batch(batch_index, translated)
            for item in translated:
                known[item["id"]] = item["text"]
            completed_batches += 1
            if on_batch is not None:
                on_batch(
                    [
                        {"id": segment_id, "text": known[segment_id]}
                        for segment_id in expected_ids
                        if segment_id in known
                    ]
                )
            if on_progress is not None:
                on_progress(completed_batches, len(batches))

        if len(batches) <= 1 or max_workers == 1:
            for batch_index, batch in enumerate(batches):
                segment_ids = [str(segment["id"]) for segment in batch]
                if on_batch_started is not None:
                    on_batch_started(batch_index, segment_ids)
                try:
                    result = self._translate_logical_batch(
                        segments,
                        batch,
                        system_prompt=system_prompt,
                        review_prompt=review_prompt,
                        review_rounds=review_rounds,
                        draft_pass=draft_pass,
                        draft_translations=source_drafts,
                        comparison_translations=source_comparisons,
                    )
                except Exception as error:
                    if on_batch_failed is not None:
                        on_batch_failed(batch_index, segment_ids, str(error))
                    raise
                accept_batch(batch_index, *result)
                if should_defer is not None and should_defer():
                    raise TranslationDeferred("번역 서버 용량 변경으로 대기합니다.")
                if should_pause is not None and should_pause():
                    raise TranslationPaused(
                        "translation paused after checkpoint"
                    )
        else:
            self._translate_batches_in_parallel(
                segments,
                batches,
                system_prompt=system_prompt,
                review_prompt=review_prompt,
                review_rounds=review_rounds,
                draft_pass=draft_pass,
                draft_translations=source_drafts,
                comparison_translations=source_comparisons,
                max_workers=max_workers,
                accept_batch=accept_batch,
                on_batch_started=on_batch_started,
                on_batch_failed=on_batch_failed,
                should_pause=should_pause,
                should_defer=should_defer,
            )

        result = [
            {"id": segment_id, "text": known[segment_id]}
            for segment_id in expected_ids
            if segment_id in known
        ]
        return validate_translation_items(result, expected_ids)

    def _translate_batches_in_parallel(
        self,
        all_segments: Sequence[Mapping[str, Any]],
        batches: Sequence[Sequence[Mapping[str, Any]]],
        *,
        system_prompt: str,
        review_prompt: str,
        review_rounds: int,
        draft_pass: bool,
        draft_translations: Mapping[str, str],
        comparison_translations: Mapping[str, str],
        max_workers: int,
        accept_batch: Callable[
            [int, list[dict[str, str]], str | None], None
        ],
        on_batch_started: Callable[[int, list[str]], None] | None,
        on_batch_failed: Callable[[int, list[str], str], None] | None,
        should_pause: Callable[[], bool] | None,
        should_defer: Callable[[], bool] | None,
    ) -> None:
        worker_count = min(max_workers, len(batches))
        executor = ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="translation-batch",
        )
        next_batch = 0
        in_flight: dict[
            Future[tuple[list[dict[str, str]], str | None]],
            int,
        ] = {}
        first_error: BaseException | None = None
        pause_requested = False
        defer_requested = False

        def fill_available_slots() -> None:
            nonlocal next_batch
            while len(in_flight) < worker_count and next_batch < len(batches):
                batch_index = next_batch
                batch = batches[batch_index]
                next_batch += 1
                if on_batch_started is not None:
                    on_batch_started(
                        batch_index,
                        [str(segment["id"]) for segment in batch],
                    )
                future = executor.submit(
                    self._translate_logical_batch,
                    all_segments,
                    batch,
                    system_prompt=system_prompt,
                    review_prompt=review_prompt,
                    review_rounds=review_rounds,
                    draft_pass=draft_pass,
                    draft_translations=draft_translations,
                    comparison_translations=comparison_translations,
                )
                in_flight[future] = batch_index

        try:
            fill_available_slots()
            while in_flight:
                done, _pending = wait(
                    tuple(in_flight),
                    return_when=FIRST_COMPLETED,
                )
                for future in sorted(done, key=in_flight.__getitem__):
                    batch_index = in_flight.pop(future)
                    try:
                        result = future.result()
                    except BaseException as error:
                        if on_batch_failed is not None:
                            on_batch_failed(
                                batch_index,
                                [
                                    str(segment["id"])
                                    for segment in batches[batch_index]
                                ],
                                str(error),
                            )
                        if first_error is None:
                            first_error = error
                    else:
                        try:
                            accept_batch(batch_index, *result)
                        except BaseException as error:
                            if first_error is None:
                                first_error = error
                if (
                    first_error is None
                    and not pause_requested
                    and not defer_requested
                    and should_defer is not None
                    and should_defer()
                ):
                    defer_requested = True
                if (
                    first_error is None
                    and not pause_requested
                    and not defer_requested
                    and should_pause is not None
                    and should_pause()
                ):
                    pause_requested = True
                if first_error is None and not pause_requested and not defer_requested:
                    fill_available_slots()
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

        if first_error is not None:
            raise first_error
        if defer_requested:
            raise TranslationDeferred("번역 서버 용량 변경으로 대기합니다.")
        if pause_requested:
            raise TranslationPaused("translation paused after checkpoint")

    def _translate_logical_batch(
        self,
        all_segments: Sequence[Mapping[str, Any]],
        batch: Sequence[Mapping[str, Any]],
        *,
        system_prompt: str,
        review_prompt: str,
        review_rounds: int,
        draft_pass: bool,
        draft_translations: Mapping[str, str],
        comparison_translations: Mapping[str, str],
    ) -> tuple[list[dict[str, str]], str | None]:
        reference_context = self._reference_context(
            all_segments,
            batch,
            before=5,
            after=3,
        )
        if draft_pass:
            draft = self._translate_batch_with_recovery(
                batch,
                reference_context,
                system_prompt,
                all_segments,
            )
        else:
            draft = [
                {
                    "id": str(segment["id"]),
                    "text": draft_translations[str(segment["id"])],
                }
                for segment in batch
            ]
        translated = draft
        if review_rounds:
            for _round in range(review_rounds):
                reviewed = self._review_batch_with_recovery(
                    batch,
                    reference_context,
                    translated,
                    review_prompt,
                    all_segments,
                    all_draft_translations=draft_translations,
                    comparison_translations=comparison_translations,
                )
                if reviewed == translated:
                    break
                translated = reviewed
        return translated, None

    @staticmethod
    def _reference_context(
        all_segments: Sequence[Mapping[str, Any]],
        targets: Sequence[Mapping[str, Any]],
        *,
        before: int,
        after: int,
    ) -> list[Mapping[str, Any]]:
        if not targets:
            return []
        indices = {
            str(segment["id"]): index
            for index, segment in enumerate(all_segments)
        }
        target_indices = [indices[str(segment["id"])] for segment in targets]
        target_ids = {str(segment["id"]) for segment in targets}
        start = max(0, min(target_indices) - before)
        end = min(len(all_segments), max(target_indices) + after + 1)
        return [
            segment
            for segment in all_segments[start:end]
            if str(segment["id"]) not in target_ids
        ]

    def _translate_batch_with_recovery(
        self,
        segments: Sequence[Mapping[str, Any]],
        reference_context: Sequence[Mapping[str, Any]] = (),
        system_prompt: str = KOREAN_JAV_DRAFT_PROMPT,
        all_segments: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, str]]:
        try:
            return self._translate_batch(
                segments,
                reference_context,
                system_prompt,
            )
        except ExternalServiceError as error:
            if (
                len(segments) <= 1
                or not _recoverable_translation_batch_error(error)
            ):
                raise
            midpoint = len(segments) // 2
            LOGGER.warning(
                "translation batch exceeded a recoverable response limit; "
                "retrying as %d and %d segment batches",
                midpoint,
                len(segments) - midpoint,
            )
            left = segments[:midpoint]
            right = segments[midpoint:]
            if all_segments is None:
                left_context = [*reference_context, *right]
                right_context = [*reference_context, *left]
            else:
                left_context = self._reference_context(
                    all_segments,
                    left,
                    before=5,
                    after=3,
                )
                right_context = self._reference_context(
                    all_segments,
                    right,
                    before=5,
                    after=3,
                )
            return [
                *self._translate_batch_with_recovery(
                    left,
                    left_context,
                    system_prompt,
                    all_segments,
                ),
                *self._translate_batch_with_recovery(
                    right,
                    right_context,
                    system_prompt,
                    all_segments,
                ),
            ]

    def _review_batch_with_recovery(
        self,
        segments: Sequence[Mapping[str, Any]],
        reference_context: Sequence[Mapping[str, Any]],
        drafts: Sequence[Mapping[str, str]],
        review_prompt: str,
        all_segments: Sequence[Mapping[str, Any]] | None = None,
        *,
        all_draft_translations: Mapping[str, str] | None = None,
        comparison_translations: Mapping[str, str] | None = None,
    ) -> list[dict[str, str]]:
        try:
            return self._review_batch(
                segments,
                reference_context,
                drafts,
                review_prompt,
                all_draft_translations=all_draft_translations,
                comparison_translations=comparison_translations,
            )
        except ExternalServiceError as error:
            if (
                len(segments) <= 1
                or not _recoverable_translation_batch_error(error)
            ):
                raise
            midpoint = len(segments) // 2
            LOGGER.warning(
                "translation review batch exceeded a recoverable response "
                "limit; retrying as %d and %d segment batches",
                midpoint,
                len(segments) - midpoint,
            )
            draft_by_id = {str(item["id"]): item for item in drafts}
            left = segments[:midpoint]
            right = segments[midpoint:]
            if all_segments is None:
                left_context = [*reference_context, *right]
                right_context = [*reference_context, *left]
            else:
                left_context = self._reference_context(
                    all_segments,
                    left,
                    before=5,
                    after=3,
                )
                right_context = self._reference_context(
                    all_segments,
                    right,
                    before=5,
                    after=3,
                )
            return [
                *self._review_batch_with_recovery(
                    left,
                    left_context,
                    [draft_by_id[str(segment["id"])] for segment in left],
                    review_prompt,
                    all_segments,
                    all_draft_translations=all_draft_translations,
                    comparison_translations=comparison_translations,
                ),
                *self._review_batch_with_recovery(
                    right,
                    right_context,
                    [draft_by_id[str(segment["id"])] for segment in right],
                    review_prompt,
                    all_segments,
                    all_draft_translations=all_draft_translations,
                    comparison_translations=comparison_translations,
                ),
            ]

    @staticmethod
    def _source_segment_payload(
        segment: Mapping[str, Any],
        *,
        current_translations: Mapping[str, str] | None = None,
        prior_translations: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Expose only source fields useful for subtitle-boundary reasoning."""

        segment_id = str(segment["id"])
        payload: dict[str, Any] = {
            "id": segment_id,
            "text": str(segment["text"]),
        }
        for field in ("start", "end"):
            value = segment.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                payload[field] = float(value)
        speaker = str(segment.get("speaker", "")).strip()
        if speaker:
            payload["speaker_hint"] = speaker
        current = str(
            (current_translations or {}).get(segment_id, "")
        ).strip()
        if current:
            payload["current_translation"] = current
        prior = str(
            (prior_translations or {}).get(segment_id, "")
        ).strip()
        if prior:
            payload["prior_translation"] = prior
        return payload

    def _translate_batch(
        self,
        segments: Sequence[Mapping[str, Any]],
        reference_context: Sequence[Mapping[str, Any]] = (),
        system_prompt: str = KOREAN_JAV_DRAFT_PROMPT,
    ) -> list[dict[str, str]]:
        return self._request_translation_items(
            system_prompt=system_prompt,
            schema_name="subtitle_translation",
            error_label="translation",
            expected_ids=[str(segment["id"]) for segment in segments],
            user_payload={
                "target_segments": [
                    self._source_segment_payload(segment)
                    for segment in segments
                ],
                "reference_context": [
                    self._source_segment_payload(segment)
                    for segment in reference_context
                ],
            },
        )

    def _review_batch(
        self,
        segments: Sequence[Mapping[str, Any]],
        reference_context: Sequence[Mapping[str, Any]],
        drafts: Sequence[Mapping[str, str]],
        review_prompt: str,
        *,
        all_draft_translations: Mapping[str, str] | None = None,
        comparison_translations: Mapping[str, str] | None = None,
    ) -> list[dict[str, str]]:
        target_ids = {str(segment["id"]) for segment in segments}
        prior_items = [
            {
                "id": str(segment["id"]),
                "text": str(
                    (comparison_translations or {}).get(
                        str(segment["id"]),
                        "",
                    )
                ).strip(),
            }
            for segment in segments
            if str(
                (comparison_translations or {}).get(
                    str(segment["id"]),
                    "",
                )
            ).strip()
        ]
        user_payload: dict[str, Any] = {
            "target_segments": [
                self._source_segment_payload(segment)
                for segment in segments
            ],
            "reference_context": [
                self._source_segment_payload(
                    segment,
                    current_translations=all_draft_translations,
                    prior_translations=comparison_translations,
                )
                for segment in reference_context
                if str(segment["id"]) not in target_ids
            ],
            "draft_translations": [dict(item) for item in drafts],
        }
        if prior_items:
            user_payload["prior_translations"] = prior_items
        return self._request_translation_items(
            system_prompt=review_prompt,
            schema_name="subtitle_translation_review",
            error_label="translation review",
            expected_ids=[str(segment["id"]) for segment in segments],
            user_payload=user_payload,
        )

    def _request_translation_items(
        self,
        *,
        system_prompt: str,
        schema_name: str,
        error_label: str,
        expected_ids: list[str],
        user_payload: Mapping[str, Any],
    ) -> list[dict[str, str]]:
        schema = {
            "type": "object",
            "properties": {
                "translations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "required": ["id", "text"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["translations"],
            "additionalProperties": False,
        }
        request_payload = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.max_output_tokens,
            # Translation needs the schema-constrained answer, not a hidden
            # reasoning trace. Thinking models can otherwise exhaust their
            # context window before emitting message.content.
            "reasoning_effort": "none",
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt,
                },
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        stage = "review" if "review" in schema_name else "draft"
        if self.provider == "openrouter":
            request_payload = _openrouter_completion_payload(
                request_payload, self.model,
                upstream_provider=self.upstream_provider, session_id=self.session_id,
                zdr=self.zdr,
            )
        elif self.provider == "venice":
            request_payload = _venice_completion_payload(request_payload)
        if self.completion_request is not None:
            response = self.completion_request(
                stage,
                self.translation_execution_mode,
                request_payload,
            )
        else:
            response = self.request(
                "POST",
                f"{self.base_url}/chat/completions",
                headers={
                    **self.headers,
                    "Content-Type": "application/json",
                    **({"X-OpenRouter-Metadata": "enabled"} if self.provider == "openrouter" else {}),
                },
                json=request_payload,
                metric_operation=(
                    "review" if stage == "review" else "translation"
                ),
            )
        if response.status_code != 200:
            raise ExternalServiceError(
                f"OpenAI-compatible {error_label} failed: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            response_payload = response.json()
            choice = response_payload["choices"][0]
            content = choice["message"]["content"]
            if str(choice.get("finish_reason", "")).strip().lower() == "length":
                raise TranslationResponseFormatError(
                    f"OpenAI-compatible {error_label} reached its output limit"
                )
            decoded = json.loads(content) if isinstance(content, str) else content
            translations = decoded["translations"]
        except TranslationResponseFormatError:
            raise
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise TranslationResponseFormatError(
                f"OpenAI-compatible {error_label} server returned invalid "
                "structured translation JSON"
            ) from error
        normalized = normalize_translation_response(translations, expected_ids)
        if self.provider == "openrouter" and self.completion_observer is not None:
            metadata = response_payload.get("openrouter_metadata") or {}
            selected = [
                item for item in metadata.get("endpoints", {}).get("available", [])
                if item.get("selected")
            ]
            usage = response_payload.get("usage") or {}
            self.completion_observer({
                "request_id": response_payload.get("id"),
                "requested_model": self.model,
                "response_model": response_payload.get("model"),
                "upstream_provider": response_payload.get("provider") or (
                    selected[0].get("provider") if selected else None
                ),
                "pinned_provider": self.upstream_provider,
                "zdr": self.zdr,
                "session_id": self.session_id,
                "guideline_role": "system",
                "guideline_sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
                "target_segment_count": len(expected_ids),
                "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            })
        return normalized


class ExternalBedrockReviewClient(OpenAICompatibleClient):
    """Expose Bedrock Converse through the translation-review interface."""

    def __init__(
        self,
        credential: str,
        model: str,
        region: str,
        *,
        max_segments: int = 30,
        max_characters: int = 6000,
        max_output_tokens: int = 4096,
        request_observer: RequestObserver | None = None,
    ) -> None:
        super().__init__(
            "https://bedrock.invalid",
            credential,
            model,
            max_segments=max_segments,
            max_characters=max_characters,
            max_output_tokens=max_output_tokens,
            attempts=1,
            request_observer=request_observer,
        )
        self.region = region.strip().lower()
        if not self.region:
            raise ValueError("Amazon Bedrock 리전이 필요합니다.")
        self.service_name = "external_model_bedrock"

    def _request_translation_items(
        self,
        *,
        system_prompt: str,
        schema_name: str,
        error_label: str,
        expected_ids: list[str],
        user_payload: Mapping[str, Any],
    ) -> list[dict[str, str]]:
        schema = {
            "type": "object",
            "properties": {
                "translations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "required": ["id", "text"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["translations"],
            "additionalProperties": False,
        }
        model_path = quote(self.model, safe="")
        response = self.request(
            "POST",
            (
                f"https://bedrock-runtime.{self.region}.amazonaws.com/"
                f"model/{model_path}/converse"
            ),
            headers={**self.headers, "Content-Type": "application/json"},
            json={
                "system": [{"text": system_prompt}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "text": json.dumps(
                                    user_payload,
                                    ensure_ascii=False,
                                )
                            }
                        ],
                    }
                ],
                "inferenceConfig": {"temperature": 0, "maxTokens": self.max_output_tokens},
                "outputConfig": {
                    "textFormat": {
                        "type": "json_schema",
                        "structure": {
                            "jsonSchema": {
                                "name": schema_name,
                                "schema": json.dumps(
                                    schema,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            }
                        },
                    }
                },
            },
            metric_operation="external_review",
        )
        if response.status_code != 200:
            raise ExternalServiceError(
                "Amazon Bedrock 외부 모델 검토 실패: "
                f"HTTP {response.status_code}: {_safe_error(response)}"
            )
        try:
            blocks = response.json()["output"]["message"]["content"]
            content = next(
                block["text"]
                for block in blocks
                if isinstance(block, Mapping) and "text" in block
            )
            decoded = json.loads(content) if isinstance(content, str) else content
            translations = decoded["translations"]
        except (KeyError, StopIteration, TypeError, ValueError) as error:
            raise TranslationResponseFormatError(
                "Amazon Bedrock 외부 모델 검토가 올바르지 않은 JSON을 "
                "반환했습니다."
            ) from error
        return normalize_translation_response(translations, expected_ids)


def external_translation_client(
    *,
    provider: str,
    base_url: str,
    credential: str,
    model: str,
    region: str,
    max_segments: int,
    max_characters: int,
    max_output_tokens: int = 4096,
    request_observer: RequestObserver | None = None,
    upstream_provider: str | None = None,
    zdr: bool = False,
    session_id: str | None = None,
    completion_observer: RequestObserver | None = None,
) -> OpenAICompatibleClient:
    """Build the selected external model client without exposing credentials."""

    if (upstream_provider or zdr) and provider != "openrouter":
        raise ValueError("추론 제공자 고정과 ZDR은 OpenRouter에서만 사용할 수 있습니다.")

    if provider == "bedrock":
        return ExternalBedrockReviewClient(
            credential,
            model,
            region,
            max_segments=max_segments,
            max_characters=max_characters,
            max_output_tokens=max_output_tokens,
            request_observer=request_observer,
        )
    if provider not in EXTERNAL_MODEL_DEFAULT_URLS:
        raise ValueError("지원하지 않는 외부 모델 제공자입니다.")
    client = OpenAICompatibleClient(
        EXTERNAL_MODEL_DEFAULT_URLS[provider],
        credential,
        model,
        max_segments=max_segments,
        max_characters=max_characters,
        max_output_tokens=max_output_tokens,
        attempts=1,
        request_observer=request_observer,
        provider=provider,
        upstream_provider=upstream_provider,
        zdr=zdr,
        session_id=session_id,
        completion_observer=completion_observer,
    )
    client.service_name = f"external_model_{provider}"
    return client


# Backward-compatible import for callers that used the former product-specific
# class name. New code should use OpenAICompatibleClient.
LMStudioClient = OpenAICompatibleClient
