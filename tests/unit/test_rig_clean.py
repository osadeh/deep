"""Cleaning up after the end-to-end tests has to work when things go wrong, or containers stay on the computer."""

import os
import signal

import pytest

from tests.e2e import rig


class Computer:
    """Has a container that can't be removed at first, and gets a signal with every command."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.left = {"ps": ["box"], "volume": ["disk"]}

    def host(self, *args: str, **_: object) -> str:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            os.kill(os.getpid(), signum)
        if args[0] == "ps" or args[:2] == ("volume", "ls"):
            return "\n".join(self.left[args[0]])
        if args[0] == "rm" and self.failures:
            self.failures -= 1
            raise rig.RigError("it is stuck")
        self.left["ps" if args[0] == "rm" else "volume"] = []
        return ""


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setattr("time.sleep", lambda s: now.__setitem__(0, now[0] + s))


def test_an_error_or_a_signal_does_not_end_it(monkeypatch: pytest.MonkeyPatch) -> None:
    computer = Computer(failures=2)
    monkeypatch.setattr(rig, "host", computer.host)
    before = signal.getsignal(signal.SIGTERM)
    rig.clean()
    assert computer.left == {"ps": [], "volume": []}
    assert signal.getsignal(signal.SIGTERM) == before


def test_it_says_why_it_failed_and_removes_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    computer = Computer(failures=9999)
    monkeypatch.setattr(rig, "host", computer.host)
    with pytest.raises(rig.RigError, match="it is stuck"):
        rig.clean()
    assert computer.left == {"ps": ["box"], "volume": []}
