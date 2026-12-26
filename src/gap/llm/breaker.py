"""A circuit breaker for model calls: rolling window, error rate, p95 latency, cooldown, one probe.

closed     every call goes through; outcomes are kept for ``window`` seconds. Once the window
           holds at least ``min_requests`` outcomes and the error rate reaches ``error_rate``,
           or the p95 latency exceeds ``p95_latency`` seconds, the breaker opens.
open       no call goes through for ``cooldown`` seconds.
half_open  after the cooldown, exactly one call (the probe) goes through. If it succeeds
           within the latency limit the breaker closes with an empty window; otherwise it
           opens again for another cooldown.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    @property
    def code(self) -> int:
        return {"closed": 0, "half_open": 1, "open": 2}[self.value]


@dataclass(frozen=True)
class BreakerConfig:
    window: float = 60.0
    min_requests: int = 10
    error_rate: float = 0.5
    p95_latency: float | None = 30.0  # seconds; None turns the latency rule off
    cooldown: float = 30.0


def p95(values: list[float]) -> float:
    """Nearest-rank 95th percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


class CircuitBreaker:
    def __init__(self, name: str, config: BreakerConfig | None = None, *, clock: Callable[[], float] = time.monotonic,
                 on_change: Callable[[str, State, State, str], None] | None = None):
        self.name, self.config, self.clock = name, config or BreakerConfig(), clock
        self.on_change = on_change
        self._lock = threading.Lock()
        self._state = State.CLOSED
        self._opened_at = 0.0
        self._probing = False
        self._outcomes: deque[tuple[float, bool, float]] = deque()  # (time, ok, latency)
        self.reason: str | None = None  # why it last opened: "error_rate" | "p95_latency" | "probe_failed"

    @property
    def state(self) -> State:
        with self._lock:
            return self._current()

    def _current(self) -> State:
        if self._state is State.OPEN and self.clock() - self._opened_at >= self.config.cooldown:
            self._move(State.HALF_OPEN, "cooldown_over")
        return self._state

    def _move(self, new: State, why: str) -> None:
        old, self._state = self._state, new
        if new is State.OPEN:
            self._opened_at, self.reason = self.clock(), why
        if new is not State.HALF_OPEN:
            self._probing = False
        if self.on_change and old is not new:
            self.on_change(self.name, old, new, why)

    def allow(self) -> bool:
        """Whether a call may go to this model now. In half-open, only the first caller gets a yes."""
        with self._lock:
            state = self._current()
            if state is State.CLOSED:
                return True
            if state is State.HALF_OPEN and not self._probing:
                self._probing = True
                return True
            return False

    def record(self, ok: bool, latency: float) -> None:
        with self._lock:
            now = self.clock()
            slow = self.config.p95_latency is not None and latency > self.config.p95_latency
            if self._state is State.HALF_OPEN:
                if ok and not slow:
                    self._outcomes.clear()
                    self._move(State.CLOSED, "probe_succeeded")
                else:
                    self._move(State.OPEN, "probe_failed")
                return
            if self._state is State.OPEN:
                return  # a call that started before the breaker opened
            self._outcomes.append((now, ok, latency))
            while self._outcomes and now - self._outcomes[0][0] > self.config.window:
                self._outcomes.popleft()
            if len(self._outcomes) < self.config.min_requests:
                return
            errors = sum(1 for _, good, _ in self._outcomes if not good)
            if errors / len(self._outcomes) >= self.config.error_rate:
                self._move(State.OPEN, "error_rate")
            elif self.config.p95_latency is not None and \
                    p95([lat for _, _, lat in self._outcomes]) > self.config.p95_latency:
                self._move(State.OPEN, "p95_latency")
