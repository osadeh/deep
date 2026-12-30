"""A deadline that can stand still: Docker being down says nothing about the new version."""

import time

import pytest

from deep.core.clock import Clock, Deadline


class FakeClock(Clock):
    def __init__(self) -> None:
        self.time = 100.0

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.time += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def test_a_changed_wall_clock_does_not_matter(monkeypatch: pytest.MonkeyPatch) -> None:
    before = Clock().now()
    monkeypatch.setattr(time, "time", lambda: 0.0)
    Clock().sleep(0.001)
    assert 0 < Clock().now() - before < 60


def test_a_deadline_passes(clock: FakeClock) -> None:
    deadline = Deadline(clock, 10)
    clock.sleep(9)
    assert (deadline.left(), deadline.passed()) == (1, False)
    clock.sleep(1)
    assert deadline.passed()
    clock.sleep(5)
    assert deadline.left() == 0


def test_a_pause_does_not_count(clock: FakeClock) -> None:
    deadline = Deadline(clock, 10)
    clock.sleep(4)
    for _ in range(2):
        deadline.pause()
        clock.sleep(1000)
        assert (deadline.left(), deadline.passed()) == (6, False)
        deadline.resume()
    clock.sleep(5)
    assert deadline.left() == 1


def test_pausing_or_resuming_twice_is_the_same_as_once(clock: FakeClock) -> None:
    deadline = Deadline(clock, 10)
    deadline.resume()
    deadline.pause()
    clock.sleep(3)
    deadline.pause()
    clock.sleep(3)
    deadline.resume()
    deadline.resume()
    assert deadline.left() == 10


def test_a_pause_does_not_bring_a_passed_deadline_back(clock: FakeClock) -> None:
    deadline = Deadline(clock, 10)
    clock.sleep(11)
    deadline.pause()
    clock.sleep(5)
    deadline.resume()
    assert deadline.passed()
