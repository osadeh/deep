"""The proof decides whether a new agent stays: an old or damaged one may not count, and giving it changes nothing."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import patch

import pytest

from deep.agent.prove import prove
from deep.core.clock import Clock
from deep.core.docker import DockerError, DockerUnreachable, Json
from deep.core.files import Damaged
from deep.core.journal import NewerFormat, Operation, Side, State
from deep.core.lock import Lock
from deep.core.proof import clear_proof, read_proof, write_proof
from deep.core.space import NoRoom, Space
from deep.core.spec import AGENT, UPDATER, container_name
from deep.core.steps import Final
from deep.rehearsal.main import rehearse
from tests.unit.machine import IMAGES, Machine
from tests.unit.replacing import V1, foreign, install, side

OP = "0002-00000002"
NEW, CHILD = container_name("agent", OP), container_name("child", OP)


# The file.


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "proofs").mkdir()
    return tmp_path


def test_a_proof_is_written_read_and_cleared(folder: Path) -> None:
    assert not read_proof(folder, V1)
    write_proof(folder, V1, Space(folder))
    assert read_proof(folder, V1)
    assert not read_proof(folder, NEW)
    assert json.loads((folder / f"proofs/{V1}.json").read_text()) == {"format": 1, "container": V1}
    clear_proof(folder, V1)
    clear_proof(folder, V1)
    assert not read_proof(folder, V1)


@pytest.mark.parametrize("damage", [b"", b'{"format": 1, "cont', b"\xff\xfe", b"[]"])
def test_a_damaged_proof_is_none_and_can_be_written_again(folder: Path, damage: bytes) -> None:
    (folder / f"proofs/{V1}.json").write_bytes(damage)
    assert not read_proof(folder, V1)
    write_proof(folder, V1, Space(folder))
    assert read_proof(folder, V1)


def test_a_proof_that_can_not_be_read_is_an_error(folder: Path) -> None:
    (folder / f"proofs/{V1}.json").mkdir()
    with pytest.raises(OSError, match=V1):
        read_proof(folder, V1)


# Giving it.


@pytest.fixture
def machine() -> Iterator[Machine]:
    """The new agent is on trial. The test does its work, so its program does nothing."""
    with Machine(idle=True, thorough=True) as machine:
        install(machine)
        begin(machine, "v2")
        machine.run(5)
        yield machine


def begin(machine: Machine, to: str) -> Operation:
    image = IMAGES[f"deep:{to}"]
    new = Side(NEW, image.id, image.version, AGENT.to_json())
    updater = Side(container_name("updater", OP), side(V1, 1).image, "1.0.0", UPDATER.to_json())
    op = Operation(OP, side(V1, 1), new, updater, state=State.SWITCHING)
    machine.context(NEW).journal.create(op)
    return op


def give(machine: Machine, container: str = NEW, locked: bool = True, to: str = "v2") -> None:
    context = machine.context(container)
    op = context.journal.open_operation() if to == "v2" else begin(machine, to)
    assert op
    lock = Lock(machine.state / "lock")
    assert not locked or lock.acquire(0, Clock())
    try:
        machine.command(lambda: prove(context, op))
    finally:
        lock.release()


def files(machine: Machine) -> dict[str, bytes]:
    found = [p for p in machine.state.rglob("*") if p.is_file() and p.name != "reserve"]
    return {str(p.relative_to(machine.state)): p.read_bytes() for p in found}


def test_a_good_new_agent_leaves_only_its_proof(machine: Machine) -> None:
    before, containers = files(machine), set(machine.containers)
    mark = len(machine.log)
    give(machine)
    assert read_proof(machine.state, NEW)
    after = files(machine)
    del after[f"proofs/{NEW}.json"]
    assert after == before
    assert set(machine.containers) == containers
    log = "\n".join(machine.log[mark:])
    assert f"{CHILD} starts" in log, "the rehearsal needs a child"
    assert ".json.new" in log.replace(f"proofs/{NEW}.json.new", ""), "and a scratch journal"
    assert foreign(machine) == []


def test_a_proof_that_is_there_is_not_given_again(machine: Machine) -> None:
    give(machine)
    mark = len(machine.log)
    give(machine)
    assert machine.log[mark:] == []


def test_the_old_agent_needs_no_rehearsal(machine: Machine) -> None:
    mark = len(machine.log)
    give(machine, V1, locked=False)
    assert read_proof(machine.state, V1)
    assert CHILD not in "\n".join(machine.log[mark:])


def test_no_proof_if_nobody_holds_the_lock(machine: Machine) -> None:
    """Then its locks don't work between containers, or the updater is gone."""
    with pytest.raises(Final):
        give(machine, locked=False)
    assert not read_proof(machine.state, NEW)


def test_no_proof_if_its_image_can_not_run_a_child() -> None:
    with Machine(idle=True) as machine:
        install(machine)
        machine.run(5)
        with pytest.raises(Final):
            give(machine, to="cannot-upgrade")
        assert not read_proof(machine.state, NEW)
        assert CHILD not in machine.containers


@pytest.mark.parametrize("ignored", ["/update", "/containers/json"])
def test_no_proof_if_it_could_not_clean_up_later(machine: Machine, ignored: str) -> None:
    """The policy can't be changed, or the labels find nothing. After `kept` it would be too late to notice."""
    real = machine.engine.request

    def request(method: str, target: str, body: Json | None, timeout: float) -> tuple[int, Any]:
        if ignored not in target:
            return real(method, target, body, timeout)
        return 200, [] if method == "GET" else {"Warnings": None}

    with patch.object(machine.engine, "request", request), pytest.raises(DockerError):
        give(machine)
    assert not read_proof(machine.state, NEW)


# What the child does.


def asked(machine: Machine, mark: int) -> list[str]:
    return [line for line in machine.log[mark:] if "containers/" in line]


def test_the_updater_is_rehearsed_and_changes_nothing(machine: Machine) -> None:
    before, mark = files(machine), len(machine.log)
    assert machine.command(lambda: rehearse(machine.state, "simulated")) == 0
    assert files(machine) == before
    assert asked(machine, mark) == []


@pytest.mark.parametrize("broken", ["Updater.may_act", "Updater.stand_by", "watch_agent", "write_proof"])
def test_a_broken_updater_is_noticed(machine: Machine, broken: str) -> None:
    def fails(*_: object) -> NoReturn:
        raise TypeError("a mistake")

    mark = len(machine.log)
    with patch(f"deep.updater.main.{broken}", fails):
        assert machine.command(lambda: rehearse(machine.state, "simulated")) == 1
    assert asked(machine, mark) == []


def test_an_updater_that_takes_the_living_for_dead_still_changes_nothing(machine: Machine) -> None:
    containers = set(machine.containers)
    with patch("deep.updater.main.is_alive", lambda *_: False):
        machine.command(lambda: rehearse(machine.state, "simulated"))
    assert set(machine.containers) == containers


def test_no_proof_without_docker(machine: Machine) -> None:
    machine.engine.up = False
    for container in (NEW, V1):
        with pytest.raises(DockerUnreachable):
            give(machine, container)
        assert not read_proof(machine.state, container)


@pytest.mark.parametrize(("text", "error"), [("", Damaged), ('{"format": 2}', NewerFormat)])
def test_no_proof_if_the_state_can_not_be_read(machine: Machine, text: str, error: type[Exception]) -> None:
    current = machine.state / "current.json"
    before = current.read_text()
    current.write_text(text)
    with pytest.raises(error):
        give(machine)
    current.write_text(before)
    op = machine.context(NEW).journal.open_operation()
    assert op
    (machine.state / f"ops/{OP}.json").write_text(text)
    for container in (NEW, V1):
        context = machine.context(container)
        lock = Lock(machine.state / "lock")
        assert lock.acquire(0, Clock())
        with pytest.raises(error):
            machine.command(lambda context=context: prove(context, op))  # type: ignore[misc]
        lock.release()
        assert not read_proof(machine.state, container)


def test_no_proof_on_a_full_disk(machine: Machine) -> None:
    machine.disk.greedy = True
    with pytest.raises(NoRoom):
        give(machine, V1)
    assert not read_proof(machine.state, V1)
