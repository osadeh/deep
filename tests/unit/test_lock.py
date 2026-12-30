"""The locks say who may act and who is alive, so they must hold between processes and end with their holder."""

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from deep.core.lock import Lock, alive_lock, is_alive
from tests.unit.test_clock import FakeClock

HOLD = """
import sys, time
from pathlib import Path
from deep.core.clock import Clock
from deep.core.lock import Lock
lock = Lock(Path(sys.argv[1]))
print(lock.acquire(0, Clock()), flush=True)
time.sleep(60)
"""


@contextmanager
def another_process_holds(path: Path) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdout=subprocess.PIPE, text=True) as holder:
        try:
            assert holder.stdout
            assert holder.stdout.readline() == "True\n"
            yield holder
        finally:
            holder.kill()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "lock"


def test_a_lock_ends_when_its_holder_is_killed(path: Path) -> None:
    lock = Lock(path)
    with another_process_holds(path) as holder:
        assert lock.held()
        assert not lock.acquire(0, FakeClock())
        holder.send_signal(signal.SIGKILL)
        holder.wait()
        assert not lock.held()
        assert lock.acquire(0, FakeClock())


def test_only_one_object_holds_it_even_in_one_process(path: Path) -> None:
    first, second = Lock(path), Lock(path)
    assert first.acquire(0, FakeClock())
    assert first.acquire(0, FakeClock()), "it has it already"
    assert not second.acquire(0, FakeClock())
    assert first.held()
    assert second.held()
    second.release()
    assert first.held(), "only the holder can release it"
    first.release()
    first.release()
    assert not first.held()
    assert second.acquire(0, FakeClock())


def test_it_waits_until_the_time_is_up(path: Path) -> None:
    first, clock = Lock(path), FakeClock()
    assert first.acquire(0, clock)
    assert not Lock(path).acquire(10, clock)
    assert clock.time == 110


def test_it_gets_the_lock_while_waiting(path: Path) -> None:
    first = Lock(path)

    class Releasing(FakeClock):
        def sleep(self, seconds: float) -> None:
            super().sleep(seconds)
            if self.time >= 103:
                first.release()

    clock = Releasing()
    assert first.acquire(0, clock)
    assert Lock(path).acquire(float("inf"), clock)
    assert clock.time < 110


def test_an_interrupted_wait_leaves_nothing_open(path: Path) -> None:
    class Killed(FakeClock):
        def sleep(self, seconds: float) -> None:
            raise SystemExit

    first = Lock(path)
    assert first.acquire(0, FakeClock())
    waiting = Lock(path)
    before = len(os.listdir("/dev/fd"))
    with pytest.raises(SystemExit):
        waiting.acquire(10, Killed())
    assert len(os.listdir("/dev/fd")) == before


def test_checking_neither_makes_nor_takes_it(path: Path) -> None:
    assert not Lock(path).held()
    assert not path.exists()
    Lock(path).create()
    assert not Lock(path).held()
    assert Lock(path).acquire(0, FakeClock())
    assert path.stat().st_mode & 0o777 == 0o600


def test_making_the_file_again_leaves_the_holder_alone(path: Path) -> None:
    first = Lock(path)
    assert first.acquire(0, FakeClock())
    Lock(path).create()
    assert first.held()


def test_who_is_alive(tmp_path: Path) -> None:
    (tmp_path / "alive").mkdir()
    mine = alive_lock(tmp_path, "deep-agent-1")
    assert not is_alive(tmp_path, "deep-agent-1")
    assert mine.acquire(0, FakeClock())
    assert is_alive(tmp_path, "deep-agent-1")
    assert not is_alive(tmp_path, "deep-agent-2")


def test_a_folder_that_is_missing_is_not_an_answer_when_locking(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        alive_lock(tmp_path, "deep-agent-1").acquire(0, FakeClock())
