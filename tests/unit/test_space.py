"""The reserve is released before the disk is full and comes back only when nobody needs the room."""

import errno
import os
import threading
from pathlib import Path

import pytest

from deep.core import limits
from deep.core.clock import Clock
from deep.core.space import NoRoom, Space, Watch
from tests.unit.test_clock import FakeClock

MB = limits.MB


class Disk(Space):
    """Has as much room as a test says. The reserve counts while it exists."""

    def __init__(self, folder: Path, free: int, kept_for_root: int = 0) -> None:
        super().__init__(folder)
        self.room, self.kept_for_root = free, kept_for_root

    def free(self) -> int:
        return self.room - (limits.RESERVE if self.has_reserve() else 0)

    def available(self) -> int:
        return self.free() - self.kept_for_root


def full(*_: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize(
    ("f_bfree", "f_bavail", "free"),
    [
        (500, 100, 484),  # ext4 keeps 384 MB for root, and 16 for itself
        (16, 0, 0),  # a full ext4
        (500, 500, 500),  # a file system that keeps nothing
    ],
)
def test_it_measures_what_can_be_used_on_the_disk_of_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, f_bfree: int, f_bavail: int, free: int
) -> None:
    asked = []

    def statvfs(path: Path) -> os.statvfs_result:
        asked.append(path)
        blocks = MB // 4096
        return os.statvfs_result((MB, 4096, 1000 * blocks, f_bfree * blocks, f_bavail * blocks, 0, 0, 0, 0, 255))

    monkeypatch.setattr(os, "statvfs", statvfs)
    space = Space(tmp_path)
    assert (space.free(), space.available()) == (free * MB, f_bavail * MB)
    assert asked == [tmp_path, tmp_path]


def test_the_reserve_is_made_whole_and_released(tmp_path: Path) -> None:
    space = Space(tmp_path)
    assert not space.has_reserve()
    space.refill()
    assert space.has_reserve()
    assert [(f.name, f.stat().st_size) for f in tmp_path.iterdir()] == [("reserve", limits.RESERVE)]
    space.release()
    space.release()
    assert not space.has_reserve()


def test_an_existing_reserve_is_left_alone(tmp_path: Path) -> None:
    space = Space(tmp_path)
    space.refill()
    before = (tmp_path / "reserve").stat()
    space.refill()
    assert (tmp_path / "reserve").stat().st_ino == before.st_ino


def test_a_smaller_reserve_is_none(tmp_path: Path) -> None:
    (tmp_path / "reserve").write_bytes(b"x")
    space = Space(tmp_path)
    assert not space.has_reserve()
    space.refill()
    assert space.has_reserve()


def test_what_a_killed_refill_left_is_released_too(tmp_path: Path) -> None:
    (tmp_path / "reserve.new").write_bytes(b"x")
    Space(tmp_path).release()
    assert list(tmp_path.iterdir()) == []


def test_no_room_for_the_reserve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("deep.core.space._allocate", full)
    with pytest.raises(NoRoom):
        Space(tmp_path).refill()
    assert list(tmp_path.iterdir()) == [], "half a reserve would take the last space"


def test_released_while_it_is_made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    space = Space(tmp_path)
    monkeypatch.setattr("deep.core.space._allocate", lambda *_: space.release())
    with pytest.raises(NoRoom):
        space.refill()
    assert not space.has_reserve()


def test_another_error_is_not_called_a_full_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr("deep.core.space._allocate", broken)
    with pytest.raises(OSError, match="Input/output") as e:
        Space(tmp_path).refill()
    assert not isinstance(e.value, NoRoom)


# Room checks.


@pytest.mark.parametrize(
    ("room", "passes", "reserve_stays"),
    [(80 * MB, True, True), (80 * MB - 1, True, False), (16 * MB, True, False), (16 * MB - 1, False, False)],
)
def test_need_uses_the_reserve_only_if_it_has_to(tmp_path: Path, room: int, passes: bool, reserve_stays: bool) -> None:
    disk = Disk(tmp_path, room)
    disk.refill()
    if passes:
        disk.need(16 * MB)
    else:
        with pytest.raises(NoRoom, match="only 15 MB are free on the disk, and 16 MB are needed"):
            disk.need(16 * MB)
    assert disk.has_reserve() == reserve_stays


def test_need_counts_what_only_root_may_use(tmp_path: Path) -> None:
    """Docker is root. Otherwise an upgrade would wait forever on a disk where it could go on."""
    Disk(tmp_path, 100 * MB, kept_for_root=100 * MB).need(16 * MB)


def test_refusing_an_operation_leaves_the_reserve(tmp_path: Path) -> None:
    disk = Disk(tmp_path, 700 * MB, kept_for_root=100 * MB)
    disk.refill()
    disk.refuse_below(536 * MB)
    with pytest.raises(NoRoom):
        disk.refuse_below(537 * MB)
    assert disk.has_reserve()


# Watching.


def test_released_at_64_mb_and_back_after_a_minute_above_1_gb(tmp_path: Path) -> None:
    clock, disk = FakeClock(), Disk(tmp_path, 0)
    watch = Watch(disk, clock)

    def look(free: int, seconds: float = 0, operation_open: bool = False) -> bool:
        clock.sleep(seconds)
        disk.room = free + (limits.RESERVE if disk.has_reserve() else 0)
        watch.look()
        watch.refill_if_due(operation_open)
        return disk.has_reserve()

    disk.refill()
    assert look(64 * MB)
    assert not look(64 * MB - 1)
    assert not look(1024 * MB, 100)
    assert not look(1024 * MB + 1, 100)
    assert not look(1024 * MB + 1, 59)
    assert not look(1024 * MB, 1), "a moment with less starts the minute again"
    assert not look(1024 * MB + 1)
    assert not look(1024 * MB + 1, 59)
    assert not look(1024 * MB + 1, 2, operation_open=True)
    assert look(1024 * MB + 1)


def test_the_thread_looks_again_and_again_even_after_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    released, never = threading.Event(), threading.Event()

    class Failing(Disk):
        looks = 0

        def free(self) -> int:
            self.looks += 1
            if self.looks == 1:
                raise OSError(errno.EIO, "Input/output error")
            return 0

        def release(self) -> None:
            released.set()

    class Ending(Clock):
        def sleep(self, seconds: float) -> None:
            assert seconds == limits.WATCH_EVERY
            if released.is_set():
                never.wait()  # it ends with the process

    Watch(Failing(tmp_path, 0), Ending()).start()
    assert released.wait(10)
    assert "Input/output error" in capfd.readouterr().err
