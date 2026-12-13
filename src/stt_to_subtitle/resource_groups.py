"""Process-local capacity control shared by GPU-backed service clients."""

from __future__ import annotations

from contextlib import contextmanager
import threading
import time
from typing import Iterator, Mapping


class ResourceGroupTimeout(RuntimeError):
    """Raised when a resource-group slot cannot be reserved in time."""


class ResourceGroupLimiter:
    """Coordinate request slots across transcription and translation clients."""

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.RLock())
        self._capacities: dict[str, int] = {}
        self._active: dict[str, int] = {}
        self._exclusive_capacities: dict[str, int] = {}
        self._exclusive: dict[str, int] = {}

    def configure(
        self,
        capacities: Mapping[str, int],
        *,
        exclusive_capacities: Mapping[str, int] | None = None,
    ) -> None:
        normalized = {
            str(group_id): max(1, int(capacity))
            for group_id, capacity in capacities.items()
            if str(group_id).strip()
        }
        normalized_exclusive = {
            str(group_id): max(1, int(capacity))
            for group_id, capacity in (exclusive_capacities or {}).items()
            if str(group_id).strip()
        }
        with self._condition:
            self._capacities = normalized
            self._exclusive_capacities = normalized_exclusive
            self._condition.notify_all()

    def capacity(self, group_id: str) -> int:
        with self._condition:
            return self._capacities.get(group_id, 1)

    def active(self, group_id: str) -> int:
        with self._condition:
            return self._active.get(group_id, 0)

    def is_exclusive(self, group_id: str) -> bool:
        with self._condition:
            return self._exclusive.get(group_id, 0) > 0

    def try_acquire(self, group_id: str) -> bool:
        with self._condition:
            if (
                self._exclusive.get(group_id, 0) > 0
                or self._active.get(group_id, 0) >= self.capacity(group_id)
            ):
                return False
            self._active[group_id] = self._active.get(group_id, 0) + 1
            return True

    def release(self, group_id: str) -> None:
        with self._condition:
            active = self._active.get(group_id, 0)
            if active <= 1:
                self._active.pop(group_id, None)
            else:
                self._active[group_id] = active - 1
            self._condition.notify_all()

    @contextmanager
    def reserve(
        self, group_id: str, *, timeout: float, exclusive: bool = False
    ) -> Iterator[None]:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                active = self._active.get(group_id, 0)
                exclusive_active = self._exclusive.get(group_id, 0)
                if exclusive:
                    exclusive_limit = min(
                        self.capacity(group_id),
                        self._exclusive_capacities.get(group_id, 1),
                    )
                    available = (
                        active == exclusive_active
                        and exclusive_active < exclusive_limit
                    )
                else:
                    available = self.try_acquire(group_id)
                if available:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ResourceGroupTimeout(
                        f"resource group '{group_id}' capacity wait timed out"
                    )
                self._condition.wait(timeout=min(1.0, remaining))
            if exclusive:
                self._exclusive[group_id] = exclusive_active + 1
                self._active[group_id] = active + 1
        try:
            yield
        finally:
            if exclusive:
                with self._condition:
                    holders = self._exclusive.get(group_id, 0)
                    if holders <= 1:
                        self._exclusive.pop(group_id, None)
                    else:
                        self._exclusive[group_id] = holders - 1
                    self.release(group_id)
            else:
                self.release(group_id)
