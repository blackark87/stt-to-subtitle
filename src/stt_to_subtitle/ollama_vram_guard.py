"""Backend-owned Ollama VRAM protection for GPU transcription jobs."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit

import requests


LOGGER = logging.getLogger(__name__)
PROTECTED_BACKENDS = frozenset({"hybrid", "whisperjav"})


class OllamaVRAMGuardError(RuntimeError):
    """The backend could not establish or maintain the VRAM guard."""


class OllamaVRAMBusy(OllamaVRAMGuardError):
    """The protected model did not leave VRAM before the deadline."""


class OllamaVRAMConflict(OllamaVRAMGuardError):
    """The protected model returned while transcription was running."""


class OllamaVRAMGuardCancelled(OllamaVRAMGuardError):
    """The owning pipeline job was stopped while waiting for VRAM."""


@dataclass(frozen=True)
class OllamaVRAMGuardSettings:
    """Validated backend configuration for one exact protected model."""

    base_url: str = ""
    target_model: str = ""
    drain_timeout_seconds: float = 600.0
    poll_interval_seconds: float = 1.0
    request_timeout_seconds: float = 30.0

    @property
    def enabled(self) -> bool:
        return bool(self.base_url.strip())

    def validate(self) -> None:
        base_url = self.base_url.strip()
        if base_url:
            parsed = urlsplit(base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(
                    "OLLAMA_VRAM_GUARD_BASE_URL must be an HTTP(S) URL"
                )
            if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError(
                    "OLLAMA_VRAM_GUARD_BASE_URL must not contain a path, "
                    "query, or fragment"
                )
        if base_url and not self.target_model.strip():
            raise ValueError("OLLAMA_VRAM_GUARD_TARGET_MODEL is required")
        if self.drain_timeout_seconds <= 0:
            raise ValueError(
                "OLLAMA_VRAM_GUARD_DRAIN_TIMEOUT_SECONDS must be positive"
            )
        if self.poll_interval_seconds <= 0:
            raise ValueError(
                "OLLAMA_VRAM_GUARD_POLL_INTERVAL_SECONDS must be positive"
            )
        if self.request_timeout_seconds <= 0:
            raise ValueError(
                "OLLAMA_VRAM_GUARD_REQUEST_TIMEOUT_SECONDS must be positive"
            )


class OllamaProcessClient(Protocol):
    def loaded_models(self) -> set[str]: ...

    def unload(self, model: str) -> None: ...


class OllamaClient:
    """Minimal client for Ollama's native process and generate endpoints."""

    def __init__(self, base_url: str, *, timeout_seconds: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        try:
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                json=dict(payload) if payload is not None else None,
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as error:
            raise OllamaVRAMGuardError(
                "Ollama API에 연결할 수 없습니다."
            ) from error
        try:
            if not 200 <= response.status_code < 300:
                raise OllamaVRAMGuardError(
                    f"Ollama API가 HTTP {response.status_code}을 반환했습니다."
                )
            try:
                body = response.json()
            except ValueError as error:
                raise OllamaVRAMGuardError(
                    "Ollama API 응답이 올바른 JSON이 아닙니다."
                ) from error
        finally:
            response.close()
        if not isinstance(body, Mapping):
            raise OllamaVRAMGuardError(
                "Ollama API 응답이 JSON 객체가 아닙니다."
            )
        return body

    def loaded_models(self) -> set[str]:
        body = self._request("GET", "/api/ps")
        models = body.get("models")
        if not isinstance(models, list):
            raise OllamaVRAMGuardError(
                "Ollama /api/ps 응답에 models 배열이 없습니다."
            )
        return {
            str(item.get("name") or item.get("model") or "").strip()
            for item in models
            if isinstance(item, Mapping)
            and str(item.get("name") or item.get("model") or "").strip()
        }

    def unload(self, model: str) -> None:
        self._request(
            "POST",
            "/api/generate",
            payload={
                "model": model,
                "prompt": "",
                "stream": False,
                "keep_alive": 0,
            },
        )


@dataclass
class OllamaVRAMLease:
    """Monitors one transcription and reports any guard violation."""

    client: OllamaProcessClient
    target_model: str
    poll_interval_seconds: float
    on_violation: Callable[[str], None]
    _stop: threading.Event = field(default_factory=threading.Event)
    _violated: threading.Event = field(default_factory=threading.Event)
    _message: str | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._watch,
            name="ollama-vram-guard",
            daemon=True,
        )
        self._thread.start()

    @property
    def violated(self) -> bool:
        return self._violated.is_set()

    def raise_if_violated(self) -> None:
        if not self.violated:
            return
        with self._lock:
            message = self._message
        raise OllamaVRAMConflict(
            message or "전사 중 보호 대상 Ollama 모델이 다시 로드되었습니다."
        )

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.poll_interval_seconds * 2))

    def _violate(self, message: str) -> None:
        with self._lock:
            if self._violated.is_set():
                return
            self._message = message
            self._violated.set()
        try:
            self.on_violation(message)
        except Exception:
            LOGGER.exception("Ollama VRAM guard violation callback failed")

    def _watch(self) -> None:
        while not self._stop.wait(self.poll_interval_seconds):
            try:
                loaded = self.client.loaded_models()
            except OllamaVRAMGuardError as error:
                if self._stop.is_set():
                    return
                self._violate(f"전사 중 Ollama 모델 상태 확인 실패: {error}")
                return
            if self._stop.is_set():
                return
            if self.target_model not in loaded:
                continue
            message = (
                "전사 중 보호 대상 Ollama 모델이 다시 로드되었습니다: "
                f"{self.target_model}"
            )
            self._violate(message)
            try:
                self.client.unload(self.target_model)
            except OllamaVRAMGuardError:
                LOGGER.exception(
                    "failed to unload protected Ollama model after violation"
                )
            return


class BackendOllamaVRAMGuard:
    """Unload one exact model, then monitor it for a transcription lifetime."""

    def __init__(
        self,
        settings: OllamaVRAMGuardSettings,
        *,
        client: OllamaProcessClient | None = None,
    ) -> None:
        settings.validate()
        if not settings.enabled:
            raise ValueError("Ollama VRAM guard requires a base URL")
        self.settings = settings
        self.client = client or OllamaClient(
            settings.base_url,
            timeout_seconds=settings.request_timeout_seconds,
        )

    def acquire(
        self,
        *,
        deadline: float,
        should_stop: Callable[[], bool],
        on_violation: Callable[[str], None],
    ) -> OllamaVRAMLease:
        """Wait until the target is absent and start lifetime monitoring."""

        last_error: OllamaVRAMGuardError | None = None
        while True:
            if should_stop():
                raise OllamaVRAMGuardCancelled(
                    "VRAM 대기 중 작업 중단이 요청되었습니다."
                )
            if time.monotonic() >= deadline:
                detail = f" 마지막 상태 확인 오류: {last_error}" if last_error else ""
                raise OllamaVRAMBusy(
                    "보호 대상 Ollama 모델을 제한 시간 안에 언로드하지 "
                    f"못했습니다.{detail}"
                )
            try:
                loaded = self.client.loaded_models()
            except OllamaVRAMGuardError as error:
                last_error = error
                LOGGER.warning(
                    "Ollama VRAM guard status check failed while waiting: %s",
                    error,
                )
                self._wait_until_next_poll(
                    deadline=deadline,
                    should_stop=should_stop,
                )
                continue
            if self.settings.target_model not in loaded:
                lease = OllamaVRAMLease(
                    client=self.client,
                    target_model=self.settings.target_model,
                    poll_interval_seconds=self.settings.poll_interval_seconds,
                    on_violation=on_violation,
                )
                lease.start()
                return lease
            try:
                self.client.unload(self.settings.target_model)
            except OllamaVRAMGuardError as error:
                last_error = error
                LOGGER.warning(
                    "Ollama VRAM guard unload failed while waiting: %s",
                    error,
                )
            else:
                last_error = None
            self._wait_until_next_poll(
                deadline=deadline,
                should_stop=should_stop,
            )

    def _wait_until_next_poll(
        self,
        *,
        deadline: float,
        should_stop: Callable[[], bool],
    ) -> None:
        """Wait in short slices so cancellation remains responsive."""

        wake_at = min(
            deadline,
            time.monotonic() + self.settings.poll_interval_seconds,
        )
        while True:
            if should_stop():
                raise OllamaVRAMGuardCancelled(
                    "VRAM 대기 중 작업 중단이 요청되었습니다."
                )
            remaining = wake_at - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.1, remaining))
            if time.monotonic() >= wake_at:
                return

    @staticmethod
    def protects_backend(backend: str) -> bool:
        return backend.strip().casefold() in PROTECTED_BACKENDS
