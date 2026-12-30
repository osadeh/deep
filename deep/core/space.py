"""Acts before the disk is full: a reserve that is released while there is still a little space, and room checks."""

import errno
import os
import sys
import threading
import traceback
from pathlib import Path

from deep.core import limits
from deep.core.clock import Clock


class NoRoom(OSError):
    """The disk is too full, even without the reserve if that may be used."""

    def __init__(self, message: str) -> None:
        super().__init__(errno.ENOSPC, message)


class Space:
    """The disk with this folder. The state is on Docker's disk, so this is about Docker too."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._reserve = folder / "reserve"
        self._filling = folder / "reserve.new"

    def available(self) -> int:
        """For everyone: the cautious number, to refuse an operation."""
        disk = os.statvfs(self.folder)
        return disk.f_bavail * disk.f_frsize

    def free(self) -> int:
        """For root, as Docker and Deep are: with what ext4 keeps for root, but without what it keeps for itself."""
        disk = os.statvfs(self.folder)
        return max(disk.f_bavail * disk.f_frsize, disk.f_bfree * disk.f_frsize - limits.HELD_BACK)

    def has_reserve(self) -> bool:
        try:
            return self._reserve.stat().st_size >= limits.RESERVE
        except FileNotFoundError:
            return False

    def release(self) -> None:
        """Anyone may do this at any time, without a lock."""
        self._reserve.unlink(missing_ok=True)
        self._filling.unlink(missing_ok=True)

    def refill(self) -> None:
        """Makes the reserve if it isn't there. Only for the agent, holding `lock`. Raises NoRoom."""
        if self.has_reserve():
            return
        try:
            file = os.open(self._filling, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                _allocate(file, limits.RESERVE)
                os.fsync(file)
            finally:
                os.close(file)
            self._filling.replace(self._reserve)
        except OSError as e:
            self._filling.unlink(missing_ok=True)
            # If the file is gone, the disk became so full meanwhile that release() was called.
            if e.errno in (errno.ENOSPC, errno.ENOENT):
                raise NoRoom("there is no room for the reserve") from e
            raise

    def need(self, size: int) -> None:
        """Before something that must not fail halfway, such as a stop. Releases the reserve if that is needed to have
        this much free(). Raises NoRoom if it isn't enough."""
        if self.free() < size:
            self.release()
            if (free := self.free()) < size:
                raise _too_little(free, size)

    def refuse_below(self, size: int) -> None:
        """Before an operation that can still be refused. Raises NoRoom if less is available(). The reserve stays."""
        if (available := self.available()) < size:
            raise _too_little(available, size)


class Watch:
    """Looks at the disk all the time, also while the main thread waits for Docker."""

    def __init__(self, space: Space, clock: Clock) -> None:
        self._space = space
        self._clock = clock
        self._ample_since: float | None = None

    def look(self) -> None:
        """Releases the reserve if the disk is nearly full, and notes since when there is plenty of room."""
        free = self._space.free()
        if free < limits.RELEASE_BELOW:
            self._space.release()
        if free <= limits.REFILL_ABOVE:
            self._ample_since = None
        elif self._ample_since is None:
            self._ample_since = self._clock.now()

    def refill_if_due(self, operation_open: bool) -> None:
        """Takes the reserve back once there has been plenty of room for a while. Only for the agent, holding `lock`.
        Raises NoRoom."""
        since = self._ample_since
        if operation_open or since is None or self._clock.now() - since < limits.REFILL_AFTER:
            return
        self._space.refill()

    def start(self) -> None:
        """Looks every 2 seconds, in a thread that ends with the process."""
        threading.Thread(target=self._run, name="space", daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                self.look()
            except OSError:  # the next look is the second try; without this thread nobody would look
                traceback.print_exc()
            self._clock.sleep(limits.WATCH_EVERY)


def _allocate(file: int, size: int) -> None:
    if sys.platform == "linux":
        os.posix_fallocate(file, 0, size)
    else:  # only for the unit tests on a Mac
        os.truncate(file, size)


def _too_little(there: int, needed: int) -> NoRoom:
    return NoRoom(f"only {there // limits.MB} MB are free on the disk, and {needed // limits.MB} MB are needed")
