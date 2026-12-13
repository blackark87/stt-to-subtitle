from collections import deque
import threading
import time
import unittest
from unittest.mock import Mock, patch

from stt_to_subtitle.ollama_vram_guard import (
    BackendOllamaVRAMGuard,
    OllamaClient,
    OllamaVRAMBusy,
    OllamaVRAMGuardCancelled,
    OllamaVRAMGuardError,
    OllamaVRAMGuardSettings,
)

TARGET_MODEL = "gemma:test"


class FakeOllamaClient:
    def __init__(self, states: list[set[str] | Exception]) -> None:
        self.states = deque(states)
        self.current: set[str] | Exception = states[-1]
        self.unloaded: list[str] = []
        self.keep_loaded = False

    def loaded_models(self) -> set[str]:
        if self.states:
            self.current = self.states.popleft()
        if isinstance(self.current, Exception):
            raise self.current
        return set(self.current)

    def unload(self, model: str) -> None:
        self.unloaded.append(model)
        if not self.keep_loaded and isinstance(self.current, set):
            self.current.discard(model)


def guard_settings(**overrides: object) -> OllamaVRAMGuardSettings:
    values: dict[str, object] = {
        "base_url": "http://ollama.test:11434",
        "target_model": TARGET_MODEL,
        "poll_interval_seconds": 0.01,
        "request_timeout_seconds": 0.1,
    }
    values.update(overrides)
    return OllamaVRAMGuardSettings(**values)


class BackendOllamaVRAMGuardTests(unittest.TestCase):
    def test_client_uses_exact_model_with_zero_keep_alive(self) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"done": True}
        client = OllamaClient(
            "http://ollama.test:11434",
            timeout_seconds=3,
        )

        with patch(
            "stt_to_subtitle.ollama_vram_guard.requests.request",
            return_value=response,
        ) as request:
            client.unload(TARGET_MODEL)

        request.assert_called_once_with(
            "POST",
            "http://ollama.test:11434/api/generate",
            json={
                "model": TARGET_MODEL,
                "prompt": "",
                "stream": False,
                "keep_alive": 0,
            },
            timeout=3,
        )
        response.close.assert_called_once_with()

    def test_acquire_unloads_only_exact_target_model(self) -> None:
        other_models = {
            "embeddinggemma:300m",
            "guoxuter/ov_intent_analysis_sft:v7_q8",
        }
        client = FakeOllamaClient(
            [{TARGET_MODEL, *other_models}, other_models]
        )
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)

        lease = guard.acquire(
            deadline=time.monotonic() + 1,
            should_stop=lambda: False,
            on_violation=lambda _message: None,
        )
        lease.close()

        self.assertEqual(client.unloaded, [TARGET_MODEL])
        self.assertEqual(client.loaded_models(), other_models)

    def test_acquire_times_out_while_target_remains_loaded(self) -> None:
        client = FakeOllamaClient([{TARGET_MODEL}])
        client.keep_loaded = True
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)

        with self.assertRaises(OllamaVRAMBusy):
            guard.acquire(
                deadline=time.monotonic() + 0.03,
                should_stop=lambda: False,
                on_violation=lambda _message: None,
            )

        self.assertTrue(client.unloaded)
        self.assertEqual(set(client.unloaded), {TARGET_MODEL})

    def test_acquire_retries_transient_status_failures(self) -> None:
        client = FakeOllamaClient(
            [OllamaVRAMGuardError("temporary"), set()]
        )
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)

        lease = guard.acquire(
            deadline=time.monotonic() + 1,
            should_stop=lambda: False,
            on_violation=lambda _message: None,
        )
        lease.close()

        self.assertFalse(lease.violated)

    def test_acquire_retries_transient_unload_failures(self) -> None:
        client = Mock()
        client.loaded_models.side_effect = [
            {TARGET_MODEL},
            {TARGET_MODEL},
            set(),
        ]
        client.unload.side_effect = [
            OllamaVRAMGuardError("temporary"),
            None,
        ]
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)

        lease = guard.acquire(
            deadline=time.monotonic() + 1,
            should_stop=lambda: False,
            on_violation=lambda _message: None,
        )
        lease.close()

        self.assertEqual(client.unload.call_count, 2)

    def test_acquire_honors_cancellation_while_retrying(self) -> None:
        client = FakeOllamaClient([OllamaVRAMGuardError("temporary")])
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)
        stop_checks = iter((False, True))

        with self.assertRaises(OllamaVRAMGuardCancelled):
            guard.acquire(
                deadline=time.monotonic() + 1,
                should_stop=lambda: next(stop_checks),
                on_violation=lambda _message: None,
            )

    def test_reappearance_violates_lease_and_unloads_target(self) -> None:
        client = FakeOllamaClient([set(), {TARGET_MODEL}])
        violation = threading.Event()
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)

        lease = guard.acquire(
            deadline=time.monotonic() + 1,
            should_stop=lambda: False,
            on_violation=lambda _message: violation.set(),
        )
        self.assertTrue(violation.wait(1))
        lease.close()

        self.assertTrue(lease.violated)
        self.assertEqual(client.unloaded, [TARGET_MODEL])

    def test_monitor_fails_closed_when_process_state_is_unavailable(self) -> None:
        client = FakeOllamaClient(
            [set(), OllamaVRAMGuardError("unavailable")]
        )
        violation = threading.Event()
        guard = BackendOllamaVRAMGuard(guard_settings(), client=client)

        lease = guard.acquire(
            deadline=time.monotonic() + 1,
            should_stop=lambda: False,
            on_violation=lambda _message: violation.set(),
        )
        self.assertTrue(violation.wait(1))
        lease.close()

        self.assertTrue(lease.violated)
        self.assertEqual(client.unloaded, [])

    def test_settings_reject_url_with_api_path(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not contain a path"):
            guard_settings(base_url="http://ollama.test:11434/api").validate()

    def test_settings_allow_empty_target_while_guard_is_disabled(self) -> None:
        settings = OllamaVRAMGuardSettings()

        settings.validate()

        self.assertFalse(settings.enabled)

    def test_settings_require_target_when_guard_is_enabled(self) -> None:
        with self.assertRaisesRegex(ValueError, "TARGET_MODEL is required"):
            guard_settings(target_model="").validate()

    def test_only_hybrid_and_whisperjav_are_protected(self) -> None:
        self.assertTrue(BackendOllamaVRAMGuard.protects_backend("hybrid"))
        self.assertTrue(BackendOllamaVRAMGuard.protects_backend("whisperjav"))
        self.assertFalse(BackendOllamaVRAMGuard.protects_backend("kotoba"))
        self.assertFalse(BackendOllamaVRAMGuard.protects_backend("whisperx"))


if __name__ == "__main__":
    unittest.main()
