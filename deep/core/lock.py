"""File locks that work between containers. The kernel drops them when the holder dies, and they need no disk space.

`lock` in the state folder decides who may act. `alive/<container>` is held by that agent or updater for its whole life.
"""

import fcntl
import os
from pathlib import Path

from deep.core import limits
from deep.core.clock import Clock


class Lock:
    """One object holds it at most once. Others can't hold it meanwhile, not even in the same process."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._file: int | None = None

    def create(self) -> None:
        """Makes the file without locking it, so that taking the lock later needs no space on the disk."""
        os.close(self._open())

    def delete(self) -> None:
        """Only once nobody will want it any more: a new file with this name would be another lock."""
        self._path.unlink(missing_ok=True)

    def acquire(self, wait: float, clock: Clock) -> bool:
        """Tries for this many seconds, at least once, and says whether this object holds it now.

        One attempt can fail although nobody holds it, because held() locks it for a moment. Raises OSError if the file
        can't be opened.
        """
        if self._file is not None:
            return True
        file = self._open()
        end = clock.now() + wait
        try:
            while not _try(file, fcntl.LOCK_EX):
                if clock.now() >= end:
                    return False
                clock.sleep(min(limits.LOOK_EVERY, max(0.0, end - clock.now())))
            self._file, file = file, -1
        finally:
            if file >= 0:
                os.close(file)
        return True

    def release(self) -> None:
        """Releasing it twice is the same as once."""
        if self._file is not None:
            file, self._file = self._file, None
            os.close(file)

    def held(self) -> bool:
        """Whether anyone holds it, this object included. Without a file nobody does."""
        try:
            file = os.open(self._path, os.O_RDONLY)
        except FileNotFoundError:
            return False
        try:
            return not _try(file, fcntl.LOCK_SH)
        finally:
            os.close(file)

    def _open(self) -> int:
        return os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)


def alive_lock(state: Path, container: str) -> Lock:
    return Lock(state / "alive" / container)


def is_alive(state: Path, container: str) -> bool:
    """Whether this agent or updater is running, whatever Docker says."""
    return alive_lock(state, container).held()


def _try(file: int, kind: int) -> bool:
    try:
        fcntl.flock(file, kind | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
