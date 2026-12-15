"""Brute-force limits for spoken/keyed codes: per call, and per number per hour."""

from __future__ import annotations

HOUR_SECONDS = 3600


class Lockout:
    """In-memory failure tracking.

    - ``per_call`` failures on one call: no more attempts on that call.
    - ``per_hour`` failures from one number within an hour: the number is
      locked for ``lock_seconds``, whatever call it rings in on.
    """

    def __init__(self, per_call: int = 3, per_hour: int = 5, lock_seconds: int = 86400):
        self._per_call = per_call
        self._per_hour = per_hour
        self._lock_seconds = lock_seconds
        self._call_failures: dict[tuple[str, str], int] = {}
        self._number_failures: dict[str, list[float]] = {}
        self._locks: dict[str, float] = {}

    def locked_until(self, number: str, at: float) -> float | None:
        until = self._locks.get(number)
        if until is None or at >= until:
            return None
        return until

    def allowed(self, number: str, call_sid: str, at: float) -> bool:
        if self.locked_until(number, at) is not None:
            return False
        return self._call_failures.get((number, call_sid), 0) < self._per_call

    def record_failure(self, number: str, call_sid: str, at: float) -> None:
        key = (number, call_sid)
        self._call_failures[key] = self._call_failures.get(key, 0) + 1
        recent = [t for t in self._number_failures.get(number, []) if at - t < HOUR_SECONDS]
        recent.append(at)
        self._number_failures[number] = recent
        # An active lock is not extended; a new one starts only once it has lapsed.
        if len(recent) >= self._per_hour and self.locked_until(number, at) is None:
            self._locks[number] = at + self._lock_seconds

    def record_success(self, number: str, call_sid: str, at: float) -> None:
        # Deliberately keeps all failure history: one right code must not buy
        # a fresh allowance of wrong ones, and never lifts a lock.
        return None
