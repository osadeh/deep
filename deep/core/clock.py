"""The only source of time for decisions. A wrong or changed wall clock doesn't matter to it."""

import time


class Clock:
    def now(self) -> float:
        """Seconds since some fixed moment."""
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class Deadline:
    """Runs out after this many seconds, not counting those between pause() and resume()."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self._clock = clock
        self._end = clock.now() + seconds
        self._paused_at: float | None = None

    def left(self) -> float:
        """Never less than 0."""
        now = self._clock.now() if self._paused_at is None else self._paused_at
        return max(0.0, self._end - now)

    def passed(self) -> bool:
        return self.left() == 0

    def pause(self) -> None:
        """Pausing twice is the same as once."""
        if self._paused_at is None:
            self._paused_at = self._clock.now()

    def resume(self) -> None:
        if self._paused_at is not None:
            self._end += self._clock.now() - self._paused_at
            self._paused_at = None
