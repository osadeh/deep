"""Switching agents and updaters on and off, and tidying up: nothing is stopped that cannot come back, nor removed
that someone needs or that isn't Deep's."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from deep.core import limits
from deep.core.clock import Clock
from deep.core.containers import make, read_current, tidy, turn_off, turn_on, write_current
from deep.core.docker import DockerError, Json, NameTaken
from deep.core.files import Damaged
from deep.core.journal import NewerFormat, Operation, Side, State, side_to_json
from deep.core.lock import alive_lock
from deep.core.space import NoRoom, Space
from deep.core.spec import UPDATER, SpecError, container_name
from tests.unit.machine import IMAGES, Machine
from tests.unit.replacing import FOREIGN, V0, V1, foreign, install, side

OP = "0002-00000002"
NEW, NEW_UPDATER = container_name("agent", OP), container_name("updater", OP)


@pytest.fixture
def machine() -> Iterator[Machine]:
    """Version 1 runs and version 0 is the previous one. Their programs do nothing."""
    with Machine(idle=True) as machine:
        install(machine)
        machine.run(5)
        yield machine


def updater() -> Side:
    image = IMAGES["deep:v1"]
    return Side(NEW_UPDATER, image.id, image.version, UPDATER.to_json())


def do(machine: Machine, action: Callable[[], None]) -> list[str]:
    """Returns what it did to Docker."""
    before = len(machine.log)
    machine.command(action)
    return [line.split("containers/")[1] for line in machine.log[before:] if "containers/" in line]


def state(machine: Machine, name: str) -> str:
    there = machine.containers.get(name)
    return f"{there.status} {there.policy}" if there else "gone"


# Off.


def test_first_the_policy_then_the_stop(machine: Machine) -> None:
    context = machine.context(NEW_UPDATER)
    assert do(machine, lambda: turn_off(context, V1, NEW)) == [f"{V1}/update no: 200", f"{V1}/stop: 204"]
    assert state(machine, V1) == "exited no"
    do(machine, lambda: turn_off(context, V1, NEW))
    assert state(machine, V1) == "exited no"


def test_what_can_not_be_turned_off_goes_on_running(machine: Machine) -> None:
    machine.disk.greedy = True
    with pytest.raises((DockerError, OSError)):
        do(machine, lambda: turn_off(machine.context(NEW_UPDATER), V1, NEW))
    assert state(machine, V1) == "running always"


def test_a_policy_that_docker_did_not_change_is_noticed(machine: Machine) -> None:
    real = machine.engine.request

    def request(method: str, target: str, body: Json | None, timeout: float) -> tuple[int, Any]:
        return (200, {"Warnings": None}) if "/update" in target else real(method, target, body, timeout)

    with patch.object(machine.engine, "request", request), pytest.raises(DockerError):
        do(machine, lambda: turn_off(machine.context(NEW_UPDATER), V1, NEW))
    assert state(machine, V1) == "running always"


def test_without_room_to_start_the_successor_it_is_not_stopped(machine: Machine) -> None:
    context = machine.context(NEW_UPDATER)
    context.space.release()
    machine.disk.fill(leave=limits.START_ROOM - 4096)
    with pytest.raises(NoRoom):
        do(machine, lambda: turn_off(context, V1, NEW))
    assert machine.containers[V1].status == "running"
    do(machine, lambda: turn_off(context, V1, None))
    assert state(machine, V1) == "exited no", "nobody has to start, so no room is needed"


def test_the_reserve_is_used_for_the_successor(machine: Machine) -> None:
    context = machine.context(NEW_UPDATER)
    machine.disk.fill(leave=2 << 20)
    do(machine, lambda: turn_off(context, V1, NEW))
    assert state(machine, V1) == "exited no"
    assert not context.space.has_reserve()


@pytest.mark.parametrize("why", ["it never was", "Docker hides it"])
def test_what_docker_does_not_know_is_off_only_if_it_is_not_alive(machine: Machine, why: str) -> None:
    context, name = machine.context(V1), NEW
    if why == "Docker hides it":
        do(machine, lambda: make(context, side(NEW, 2), "no"))
        machine.containers[NEW].lies = "hidden"
    assert do(machine, lambda: turn_off(context, name, None)) == []
    lock = alive_lock(machine.state, name)
    assert lock.acquire(0, Clock())
    with pytest.raises(DockerError) as e:
        do(machine, lambda: turn_off(context, name, None))
    assert e.value.status == 404
    lock.release()


@pytest.mark.parametrize("name", FOREIGN)
def test_others_are_never_turned_off(machine: Machine, name: str) -> None:
    with pytest.raises(DockerError):
        do(machine, lambda: turn_off(machine.context(V1), name, None))
    assert foreign(machine) == []


# On.


def test_first_the_policy_then_the_start(machine: Machine) -> None:
    context = machine.context(NEW_UPDATER)
    do(machine, lambda: turn_off(context, V1, NEW))
    done = do(machine, lambda: turn_on(context, side(V1, 1)))
    assert done == [f"{V1}/update always: 200", f"{V1}/start: 204"]
    assert state(machine, V1) == "running always"


def test_what_runs_goes_on_running(machine: Machine) -> None:
    starts = machine.containers[V1].starts
    do(machine, lambda: turn_on(machine.context(NEW_UPDATER), side(V1, 1)))
    assert (state(machine, V1), machine.containers[V1].starts) == ("running always", starts)


def test_what_is_gone_is_created_again(machine: Machine) -> None:
    machine.engine.delete(machine.containers[V1])
    (machine.state / "alive" / V1).unlink()
    do(machine, lambda: turn_on(machine.context(NEW_UPDATER), side(V1, 1)))
    assert state(machine, V1) == "running always"
    assert machine.containers[V1].image.id == side(V1, 1).image


# Making one.


def test_its_alive_file_is_there_before_the_container(machine: Machine) -> None:
    """So that taking the lock later needs no space."""
    before = len(machine.log)
    do(machine, lambda: make(machine.context(V1), updater(), "always"))
    made = [line for line in machine.log[before:] if NEW_UPDATER in line]
    assert "alive/" in made[0]
    assert "create" in made[1]
    assert state(machine, NEW_UPDATER) == "created always"


def test_making_it_again_sets_the_policy_and_keeps_the_rest(machine: Machine) -> None:
    context = machine.context(NEW_UPDATER)
    was = machine.containers[V1].id
    do(machine, lambda: make(context, side(V1, 1), "no"))
    assert (machine.containers[V1].id, state(machine, V1)) == (was, "running no")


def test_what_this_version_can_not_start_is_not_made(machine: Machine) -> None:
    new = side(NEW, 2)
    new.spec = {**new.spec, "privileged": True}
    with pytest.raises(SpecError):
        do(machine, lambda: make(machine.context(V1), new, "no"))
    assert state(machine, NEW) == "gone"


def test_a_name_that_others_have(machine: Machine) -> None:
    with pytest.raises(NameTaken):
        do(machine, lambda: make(machine.context(V1), side(FOREIGN[2], 1), "always"))
    assert foreign(machine) == []


# Tidying up.


STRAYS = [container_name(role, "0001-0000000a") for role in ("agent", "updater", "probe", "child")]


def fill(machine: Machine, op_state: State | None, reason: str | None = None) -> None:
    """An operation with all its containers, and some that are left from earlier. They run and have files."""
    context = machine.context(V1)
    if op_state:
        op = Operation(OP, side(V1, 1), side(NEW, 2), updater(), state=op_state, reason=reason)
        context.journal.create(op)

    def create() -> None:
        for one in (side(NEW, 2), updater(), *(side(name, 1) for name in STRAYS)):
            make(context, one, "always")
            context.docker.start(one.container)

    machine.command(create)
    for name in (V0, V1, NEW, NEW_UPDATER, *STRAYS):
        (machine.state / "proofs" / f"{name}.json").write_text("{}")
    machine.run(1)


def left(machine: Machine) -> set[str]:
    """The containers of this installation. Each has to have its files, and nobody else."""
    names = set(machine.containers) - set(FOREIGN)
    assert {p.name for p in (machine.state / "alive").iterdir()} == names
    assert {p.stem for p in (machine.state / "proofs").iterdir()} == names
    return names


@pytest.mark.parametrize(
    ("op_state", "reason", "needed"),
    [
        (None, None, False),
        (State.REQUESTED, None, True),
        (State.PREPARING, None, True),
        (State.PREPARING, "given up", False),
        (State.SWITCHING, None, True),
        (State.RESTORING, "no proof", True),
        (State.ATTENTION, "no proof", True),
        (State.KEPT, None, False),
        (State.RESTORED, "no proof", False),
        (State.DONE, None, False),
    ],
)
def test_what_nobody_needs_is_removed(
    machine: Machine, op_state: State | None, reason: str | None, needed: bool
) -> None:
    fill(machine, op_state, reason)
    do(machine, lambda: tidy(machine.context(V1)))
    assert left(machine) == {V0, V1} | ({NEW, NEW_UPDATER} if needed else set())
    assert state(machine, V1) == "running always"
    assert foreign(machine) == []


def test_it_never_removes_itself(machine: Machine) -> None:
    """Also if current.json doesn't name it."""
    fill(machine, None)
    do(machine, lambda: tidy(machine.context(NEW)))
    assert left(machine) == {V0, V1, NEW}
    assert state(machine, NEW) == "running always"


def test_what_docker_hides_keeps_its_alive_file(machine: Machine) -> None:
    """Otherwise it could come back and hold a lock that nobody sees."""
    fill(machine, None)
    hidden = machine.containers[STRAYS[1]]
    hidden.lies = "hidden"
    do(machine, lambda: tidy(machine.context(V1)))
    assert hidden.name in machine.containers
    assert (machine.state / "alive" / hidden.name).exists()
    hidden.lies = ""
    do(machine, lambda: tidy(machine.context(V1)))
    assert left(machine) == {V0, V1}


def test_tools_are_none_of_its_business(machine: Machine) -> None:
    """They will have this installation's label too, but another role, or none."""
    tools: dict[str, dict[str, str]] = {"a-tool": {"deep.role": "tool"}, "another": {}}
    for name, labels in tools.items():
        machine.docker().create(name, {"Image": "deep:v1", "Labels": labels})
    do(machine, lambda: tidy(machine.context(V1)))
    assert {name: state(machine, name) for name in tools} == {name: "created no" for name in tools}


def test_a_copy_with_the_same_labels_is_left_alone(machine: Machine) -> None:
    """Such as `docker run` with the labels of one of Deep's containers, or one that someone has renamed."""
    labels = {"deep.role": "updater", "deep.op": "0001-0000000a"}
    machine.docker().create("my-copy", {"Image": "deep:v1", "Labels": labels})
    machine.docker().set_restart("my-copy", "always")
    do(machine, lambda: tidy(machine.context(V1)))
    assert state(machine, "my-copy") == "created always"


@pytest.mark.parametrize("names", [None, []])
def test_what_docker_lists_without_a_name_does_not_stop_it(machine: Machine, names: list[str] | None) -> None:
    fill(machine, None)
    context = machine.context(V1)
    real = context.docker.find
    labels = {"deep.role": "probe", "deep.op": "0001-0000000b"}
    nameless = {"Id": "f" * 64, "Names": names, "Labels": labels}
    with patch.object(context.docker, "find", lambda wanted: [nameless, *real(wanted)]):
        do(machine, lambda: tidy(context))
    assert left(machine) == {V0, V1}


@pytest.mark.parametrize(("who", "after"), [(V1, "exited no"), (NEW, "running always")])
def test_the_current_agent_turns_the_previous_one_off(machine: Machine, who: str, after: str) -> None:
    """Docker may have hidden that when it was replaced, and then brought it back."""
    machine.docker().set_restart(V0, "always")
    machine.docker().start(V0)
    machine.run(1)
    do(machine, lambda: tidy(machine.context(who)))
    assert state(machine, V0) == after


@pytest.mark.parametrize("file", ["current.json", f"ops/{OP}.json"])
@pytest.mark.parametrize(("text", "error"), [("", Damaged), ('{"format": 2}', NewerFormat)])
def test_without_knowing_who_is_needed_it_removes_nothing(
    machine: Machine, file: str, text: str, error: type[Exception]
) -> None:
    fill(machine, State.KEPT)
    (machine.state / file).write_text(text)
    before = left(machine)
    with pytest.raises(error):
        do(machine, lambda: tidy(machine.context(V1)))
    assert left(machine) == before


# current.json.


def test_who_is_current(tmp_path: Path) -> None:
    current, previous = side(V1, 1), side(V0, 0)
    current.extra = {"from a newer version": 1}
    write_current(tmp_path, current, None, Space(tmp_path))
    assert read_current(tmp_path) == (current, None)
    write_current(tmp_path, current, previous, Space(tmp_path))
    assert read_current(tmp_path) == (current, previous)
    data = json.loads((tmp_path / "current.json").read_text())
    assert data == {"format": 1, "current": side_to_json(current), "previous": side_to_json(previous)}


def test_nobody_is_current(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_current(tmp_path)


GOOD = {"format": 1, "current": side_to_json(side(V1, 1)), "previous": None}


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"format": 2}, NewerFormat),
        ({"format": 2, "current": None}, NewerFormat),
        ({"format": None}, Damaged),
        ({"current": None}, Damaged),
        ({"current": {"container": V1}}, Damaged),
        ({"previous": {"container": V1}}, Damaged),
        ({"previous": 5}, Damaged),
    ],
)
def test_who_is_current_is_not_guessed(tmp_path: Path, change: dict[str, Any], error: type[Exception]) -> None:
    (tmp_path / "current.json").write_text(json.dumps({**GOOD, **change}))
    with pytest.raises(error):
        read_current(tmp_path)


def test_no_room_to_write_who_is_current(machine: Machine) -> None:
    before = (machine.state / "current.json").read_bytes()
    machine.disk.greedy = True
    with pytest.raises(NoRoom):
        write_current(machine.state, side(NEW, 2), side(V1, 1), Space(machine.state))
    assert (machine.state / "current.json").read_bytes() == before
