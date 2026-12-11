"""Per-turn model budgets and process-local circuit breakers."""

import asyncio
import time
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from ..observability import RequestTrace, request_trace


class ModelBudget:
    def __init__(self, token_limit: int, seconds: float):
        self.state = request_trace.get() or RequestTrace("", time.monotonic())
        self.token_limit = token_limit
        self.deadline = self.state.started + seconds

    def seconds_left(self) -> float:
        return self.deadline - time.monotonic()

    def reserve(self, amount: int) -> bool:
        if self.seconds_left() <= 0 or self.state.tokens_reserved + amount > self.token_limit:
            return False
        self.state.tokens_reserved += amount
        return True

    def settle(self, reserved: int, actual: int | None) -> None:
        if actual is not None:
            self.state.tokens_reserved += actual - reserved


@dataclass
class CircuitBreaker:
    failures: int = 0
    next_probe: float = 0.0
    probing: bool = False
    generation: int = 0

    def acquire(self) -> int | None:
        if self.next_probe:
            if self.probing or time.monotonic() < self.next_probe:
                return None
            self.probing = True
        return self.generation

    def finish(self, ticket: int, outcome: str, threshold: int, cooldown: int) -> None:
        if ticket != self.generation:
            return
        was_probe = self.probing
        self.probing = False
        if outcome == "success":
            self.next_probe = 0.0
            self.failures = 0
        elif outcome == "failure":
            self.failures += 1
            if was_probe or self.failures >= threshold:
                self._open(cooldown)
        elif was_probe:
            self._open(cooldown)

    def _open(self, cooldown: int) -> None:
        self.generation += 1
        self.next_probe = time.monotonic() + cooldown


_breakers: WeakKeyDictionary = WeakKeyDictionary()


def get_breaker(provider: str, base_url: str, model: str) -> CircuitBreaker:
    registry = _breakers.setdefault(asyncio.get_running_loop(), {})
    return registry.setdefault((provider, base_url, model), CircuitBreaker())


def usage_counts(payload: dict) -> tuple[int | None, int | None]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, None
    counts = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
    return tuple(value if type(value) is int and value >= 0 else None for value in counts)
