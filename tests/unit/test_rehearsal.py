"""A new version replays a whole upgrade, both ways, before it is accepted.

Each case here breaks one function of the version that rehearses. If it were kept, no later version could replace it, or
the way back from a bad one would be missing. What the pretend Docker answers is checked in test_contract.py.
"""

import json
import os
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import patch

import pytest

from deep.agent import upgrade
from deep.agent.main import Agent
from deep.core import containers, proof
from deep.core.docker import DockerError
from deep.core.journal import Operation, OperationOpen, Side, State, side_to_json
from deep.core.lock import Lock
from deep.core.space import Space
from deep.core.steps import Context
from deep.rehearsal import main as rehearsal
from deep.updater import main as updater
from tests.unit.docker_server import DockerServer
from tests.unit.replacing import V0, V1, side

type Function = Callable[..., Any]
type Rehearse = Callable[[], int]

TOO_LONG = 20  # real seconds


class Endless(BaseException):
    """Not an Exception, so that the code under test doesn't handle it."""


@pytest.fixture(autouse=True)
def no_endless_rehearsal() -> Iterator[None]:
    """Some steps are tried without a limit. With a clock that jumps, that would never end."""

    def ring(*_: object) -> NoReturn:
        raise Endless(f"the rehearsal doesn't end within {TOO_LONG} seconds")

    before = signal.signal(signal.SIGALRM, ring)
    signal.alarm(TOO_LONG)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where temporary files go."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """The real one, which the child can only read."""
    folder = tmp_path / "state"
    for name in ("ops", "alive", "proofs", "logs"):
        (folder / name).mkdir(parents=True)
    (folder / "install.json").write_text(json.dumps({"format": 1, "install": "test-install"}))
    sides = {"current": side_to_json(side(V1, 1)), "previous": side_to_json(side(V0, 0))}
    (folder / "current.json").write_text(json.dumps({"format": 1, **sides}))
    return folder


@pytest.fixture
def rehearse(state: Path, scratch: Path, server: DockerServer) -> Rehearse:
    def run() -> int:
        return rehearsal.rehearse(state, server.path)

    return run


def everything(folder: Path) -> dict[str, tuple[int, bytes]]:
    """With the times of the folders, which also show what was made and deleted again."""
    found = [folder, *folder.rglob("*")]
    return {str(p): (p.stat().st_mtime_ns, b"" if p.is_dir() else p.read_bytes()) for p in found}


def test_a_good_version_passes_and_touches_nothing(
    rehearse: Rehearse, state: Path, scratch: Path, server: DockerServer
) -> None:
    rehearse()  # so that imports aren't measured
    before, begun = everything(state), time.monotonic()
    with patch("deep.core.space._allocate") as reserve:
        assert rehearse() == 0
    assert time.monotonic() - begun < 5, "it waits for real"
    assert not reserve.called, "/tmp is memory, and 64 MB of it are a lot on a small machine"
    assert everything(state) == before
    assert list(scratch.iterdir()) == []
    assert {(r.method, r.path) for r in server.requests} == {("GET", "/version")}


def test_a_full_disk_is_not_the_versions_fault(rehearse: Rehearse, monkeypatch: pytest.MonkeyPatch) -> None:
    """/tmp may be small, and whether there is room for the real upgrade is checked elsewhere."""
    few = 1000  # blocks
    monkeypatch.setattr(os, "statvfs", lambda _: os.statvfs_result((4096, 4096, few, few, few, 0, 0, 0, 0, 255)))
    assert rehearse() == 0


# Broken versions.

REAL: dict[str, Function] = {
    "prepare": upgrade.prepare,
    "switch": updater.switch,
    "restore": updater.restore,
    "finish": upgrade.finish,
    "give_up": upgrade.give_up,
    "turn_on": containers.turn_on,
    "turn_off": containers.turn_off,
    "tidy": containers.tidy,
    "write_current": containers.write_current,
    "wait_for_proof": proof.wait_for_proof,
}


def rehearse_with(rehearse: Rehearse, name: str, broken: Function) -> int:
    """With this function replaced in every module that uses it."""
    users = [m for n, m in list(sys.modules.items()) if n.startswith("deep.") and getattr(m, name, 0) is REAL[name]]
    assert users
    with ExitStack() as patches:
        for module in users:
            patches.enter_context(patch.object(module, name, broken))
        return rehearse()


@pytest.mark.parametrize("error", [TypeError("a mistake"), DockerError(500, "a mistake")], ids=["bug", "refused"])
@pytest.mark.parametrize("name", ["prepare", "switch", "restore", "finish", "give_up", "turn_on", "turn_off", "tidy"])
def test_a_version_in_which_something_fails(
    rehearse: Rehearse, capsys: pytest.CaptureFixture[str], name: str, error: Exception
) -> None:
    """Within a step, an error of Docker is tried again, and without a limit when cleaning up. A bug isn't."""

    def fails(*_: object, **__: object) -> NoReturn:
        raise error

    assert rehearse_with(rehearse, name, fails) == 1
    said = capsys.readouterr().out
    assert "a mistake" in said, "the cause has to get into the log"
    if isinstance(error, TypeError):
        assert f"{Path(__file__).name}:" in said, "and where it is"


@pytest.mark.parametrize(
    ("name", "says"),
    [
        ("prepare", "requested"),
        ("switch", "switching"),
        ("restore", "restoring"),
        ("finish", "kept"),
        ("give_up", "preparing"),
        ("turn_on", "not_started"),
        ("turn_off", "deep-updater-"),  # it still runs, so it can't be removed
        ("tidy", "deep-updater-"),
    ],
)
def test_a_version_in_which_something_does_nothing(
    rehearse: Rehearse, capsys: pytest.CaptureFixture[str], name: str, says: str
) -> None:
    assert rehearse_with(rehearse, name, lambda *_, **__: None) == 1
    assert says in capsys.readouterr().out, "it has to say what is different"


# These end well, except for one thing.


def leaves_the_old_agent_on(context: Context, name: str, successor: str | None) -> None:
    op = context.journal.open_operation()
    if not op or name != op.old.container:
        REAL["turn_off"](context, name, successor)


def swaps_the_sides(state: Path, current: Side, previous: Side | None, space: Space) -> None:
    first, second = (previous, current) if previous else (current, None)  # there may be no previous one at first
    REAL["write_current"](state, first, second, space)


def makes_the_loser_current(context: Context, op: Operation) -> None:
    rolled_back = op.state == State.RESTORED
    REAL["finish"](context, op)
    if rolled_back:
        REAL["write_current"](context.state, op.new, op.old, context.space)


@pytest.mark.parametrize(
    ("name", "broken", "says"),
    [
        ("turn_off", leaves_the_old_agent_on, "deep-agent-"),  # two agents would run
        ("write_current", swaps_the_sides, "current.json"),
        ("finish", makes_the_loser_current, "current.json"),
        ("wait_for_proof", lambda *_: None, "upgraded"),  # it would keep any version, however bad
    ],
)
def test_a_version_with_a_wrong_end(
    rehearse: Rehearse, capsys: pytest.CaptureFixture[str], name: str, broken: Function, says: str
) -> None:
    assert rehearse_with(rehearse, name, broken) == 1
    assert says in capsys.readouterr().out


# These would go unnoticed if the pretend machine were kinder than a real one.


def is_the_old_agent(agent: Agent, op: Operation) -> bool:
    return agent._context.container == op.old.container


def is_the_way_back(_: Agent, op: Operation) -> bool:
    return op.state == State.RESTORING


@pytest.mark.parametrize("skips", [is_the_old_agent, is_the_way_back])
def test_a_version_whose_old_agent_proves_nothing(
    rehearse: Rehearse, capsys: pytest.CaptureFixture[str], skips: Callable[[Agent, Operation], bool]
) -> None:
    """The next rollback would end in `attention`, for good."""
    real = Agent.stand_by

    def stand_by(agent: Agent, op: Operation | None) -> None:
        if not op or not skips(agent, op):
            real(agent, op)

    with patch.object(Agent, "stand_by", stand_by):
        assert rehearse() == 1
    assert "attention" in capsys.readouterr().out


def never_starts_the_updater(context: Context, op: Operation) -> None:
    context.journal.set_state(op, State.PREPARING)
    containers.make(context, op.new, "no")
    containers.make(context, op.updater, "always")
    context.journal.set_state(op, State.SWITCHING)


def takes_the_lock_again(context: Context, op: Operation) -> None:
    lock = Lock(context.state / "lock")
    if not lock.acquire(0, context.clock):
        raise OperationOpen("someone has the lock")
    try:
        REAL["switch"](context, op)
    finally:
        lock.release()


@pytest.mark.parametrize(
    ("name", "broken", "says"),
    [("prepare", never_starts_the_updater, "switching"), ("switch", takes_the_lock_again, "someone has the lock")],
)
def test_a_version_that_would_stand_still(
    rehearse: Rehearse, capsys: pytest.CaptureFixture[str], name: str, broken: Function, says: str
) -> None:
    assert rehearse_with(rehearse, name, broken) == 1
    assert says in capsys.readouterr().out


@pytest.mark.parametrize("name", ["prepare", "switch", "restore", "finish", "give_up"])
def test_a_version_that_ends_in_the_middle(rehearse: Rehearse, capsys: pytest.CaptureFixture[str], name: str) -> None:
    """Exit code 0 would mean yes."""
    assert rehearse_with(rehearse, name, lambda *_: sys.exit(0)) == 1
    assert "SystemExit" in capsys.readouterr().out


@pytest.mark.parametrize("end", [lambda: sys.exit(0), lambda: 0], ids=["exits", "returns"])
def test_an_updater_that_ends_instead_of_waiting(rehearse: Rehearse, end: Callable[[], int]) -> None:
    def run(context: Context) -> int:
        proof.write_proof(context.state, context.container, context.space)
        return end()

    with patch.object(rehearsal, "run", run):
        assert rehearse() == 1
