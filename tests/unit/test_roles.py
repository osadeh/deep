"""Asking for an upgrade, and how agent and updater live: only once, and for good."""

from collections.abc import Callable, Iterator
from typing import NoReturn
from unittest.mock import patch

import pytest

from deep.agent import main as agent
from deep.agent.request import request_upgrade
from deep.core import limits
from deep.core.clock import Clock
from deep.core.containers import make, turn_off
from deep.core.files import Damaged, read_json
from deep.core.journal import NewerFormat, Operation, OperationOpen, Side, State, Status, Step
from deep.core.lock import Lock, alive_lock, is_alive
from deep.core.proof import read_proof, write_proof
from deep.core.space import NoRoom, Watch
from deep.core.spec import AGENT, PROBE, UPDATER, container_name, to_docker
from deep.core.steps import Context
from deep.updater import main as updater
from tests.unit.machine import Machine
from tests.unit.replacing import V0, V1, install, side

STRAY = container_name("probe", "0001-0000000a")
ROLES: dict[str, Callable[[Context], int]] = {"agent": agent.run, "updater": updater.run}


@pytest.fixture
def machine() -> Iterator[Machine]:
    """Its agent does nothing."""
    with Machine(idle=True) as machine:
        install(machine)
        machine.run(5)
        yield machine


# Asking for an upgrade.


def ask(machine: Machine) -> Operation:
    context = machine.context("command")
    return machine.command(lambda: request_upgrade(context, "deep:v2", "2.0.0"))


def operations(machine: Machine) -> list[str]:
    return sorted(p.name for p in (machine.state / "ops").iterdir())


def test_a_request(machine: Machine) -> None:
    def no_docker(*_: object) -> NoReturn:
        raise AssertionError("it isn't needed, and may be down")

    with patch.object(machine.engine, "request", no_docker):
        op = ask(machine)
    old = side(V1, 1)
    assert op.id.startswith("0002-")
    assert (op.state, op.kind, op.steps) == (State.REQUESTED, "agent-upgrade", [])
    assert op.old == old
    assert op.new == Side(f"deep-agent-{op.id}", "deep:v2", "2.0.0", AGENT.to_json())
    assert op.updater == Side(f"deep-updater-{op.id}", old.image, old.version, UPDATER.to_json())
    assert machine.context(V1).journal.open_operation() == op
    assert not Lock(machine.state / "lock").held()


def test_only_one_at_a_time(machine: Machine) -> None:
    op = ask(machine)
    with pytest.raises(OperationOpen):
        ask(machine)
    assert machine.context(V1).journal.open_operation() == op
    assert len(operations(machine)) == 2
    assert not Lock(machine.state / "lock").held()


def test_no_request_while_someone_acts(machine: Machine) -> None:
    lock, before = Lock(machine.state / "lock"), operations(machine)
    assert lock.acquire(0, Clock())
    began = machine.timeline.now
    with pytest.raises(OperationOpen):
        ask(machine)
    assert limits.REQUEST_WITHIN - 1 <= machine.timeline.now - began < 2 * limits.REQUEST_WITHIN
    assert operations(machine) == before
    lock.release()
    ask(machine)


@pytest.mark.parametrize(("text", "error"), [("", Damaged), ('{"format": 2}', NewerFormat)])
@pytest.mark.parametrize("file", ["current.json", "ops/0001-00000001.json"])
def test_no_request_if_the_state_can_not_be_read(
    machine: Machine, file: str, text: str, error: type[Exception]
) -> None:
    (machine.state / file).write_text(text)
    before = operations(machine)
    with pytest.raises(error):
        ask(machine)
    assert operations(machine) == before
    assert not Lock(machine.state / "lock").held()


def test_no_room_for_a_request(machine: Machine) -> None:
    before = operations(machine)
    machine.disk.greedy = True
    with pytest.raises(NoRoom):
        ask(machine)
    assert operations(machine) == before
    assert not Lock(machine.state / "lock").held()


# Living.


@pytest.mark.parametrize("role", ROLES)
def test_it_ends_if_it_runs_already(machine: Machine, role: str) -> None:
    lock = alive_lock(machine.state, "deep-twin")
    assert lock.acquire(0, Clock())
    before = len(machine.log)
    assert machine.command(lambda: ROLES[role](machine.context("deep-twin")), seconds=120) != 0
    assert machine.log[before:] == [], "it does nothing before it knows"


@pytest.mark.parametrize("what", ["Docker is away", "current.json is damaged"])
def test_an_agent_survives_what_it_does_not_expect(what: str) -> None:
    """On a full disk an exit could be final, so it goes on and tries again."""
    with Machine() as machine:
        install(machine)
        current = machine.state / "current.json"
        good = current.read_text()
        machine.docker().create(STRAY, to_docker(PROBE, STRAY, "deep:v1", "1.0.0", "no"))
        if what == "Docker is away":
            machine.engine.up = False
        else:
            current.write_text("{")
        machine.run(60)
        assert is_alive(machine.state, V1)
        assert machine.containers[V1].starts == 1, machine.tail()
        current.write_text(good)
        machine.engine.up = True
        machine.run(60)
        assert is_alive(machine.state, V1)
        assert machine.containers[V1].starts == 1, machine.tail()
        assert STRAY not in machine.containers, "it tidies up as soon as it can"


def replacement(state: State, steps: list[Step] | None = None) -> Operation:
    op_id, old = "0002-00000002", side(V1, 1)
    helper = Side(container_name("updater", op_id), old.image, old.version, UPDATER.to_json())
    new = side(container_name("agent", op_id), 2)
    return Operation(op_id, old, new, helper, state=state, steps=steps or [])


def test_the_proof_of_an_earlier_life_does_not_count() -> None:
    """The agent may start again without the updater, so it deletes the proof itself."""
    with Machine() as machine:
        install(machine)
        write_proof(machine.state, V1, machine.context(V1).space)
        machine.run(5)
        assert is_alive(machine.state, V1)
        assert not read_proof(machine.state, V1)
        write_proof(machine.state, V1, machine.context(V1).space)
        twin = machine.context(V1)
        assert machine.command(lambda: agent.run(twin)) != 0
        assert read_proof(machine.state, V1), "it belongs to the one that lives"


def test_it_tidies_up_although_the_reserve_can_not_be_made() -> None:
    with Machine() as machine, patch.object(Watch, "refill_if_due", side_effect=NoRoom("no room")):
        install(machine)
        machine.context(V1).space.release()
        machine.docker().create(STRAY, to_docker(PROBE, STRAY, "deep:v1", "1.0.0", "no"))
        machine.run(30)
        assert STRAY not in machine.containers


def test_an_agent_that_is_not_the_current_one_only_waits() -> None:
    with Machine() as machine:
        install(machine)
        machine.docker().create(STRAY, to_docker(PROBE, STRAY, "deep:v1", "1.0.0", "no"))
        machine.docker().stop(V1, 0)
        machine.docker().start(V0)
        machine.run(100)
        assert is_alive(machine.state, V0)
        assert STRAY in machine.containers
        assert [line for line in machine.log if f"{V0}:" in line] == []


@pytest.mark.parametrize("room", [True, False])
def test_an_agent_without_docker_ends_for_a_fresh_socket_if_it_can_come_back(room: bool) -> None:
    with Machine() as machine:
        install(machine)
        machine.engine.up = False
        if not room:
            machine.disk.greedy = True
        machine.run(limits.PAUSE_LONGEST + 30)
        ended = (machine.containers[V1].status, machine.containers[V1].exit_code)
        assert ended == (("exited", limits.EXIT_FOR_RESTART) if room else ("running", 0)), machine.tail()


@pytest.mark.parametrize("state", [State.SWITCHING, State.RESTORING])
def test_a_new_agent_on_trial_never_ends_by_itself(state: State) -> None:
    """Its policy is `no`, so nobody would start it again."""
    with Machine() as machine:
        install(machine)
        op = replacement(state)
        machine.context(V1).journal.create(op)
        make(machine.context(V1), op.new, "no")
        machine.docker().start(op.new.container)
        machine.engine.up = False
        machine.run(1000)
        assert machine.containers[op.new.container].status == "running", machine.tail()


def test_a_way_back_without_tries_left_is_tried_once_more_by_a_new_updater() -> None:
    """Reboots can use them up. The old agent may be well by now, and the state `attention` would end everything."""
    with Machine() as machine:
        install(machine)
        op = replacement(State.RESTORING, [Step("check-old", Status.STARTED, limits.TRIES_RESTORING)])
        context = machine.context(V1)
        context.journal.create(op)
        make(context, op.updater, "always")
        machine.docker().start(op.updater.container)
        assert machine.run(100, lambda: context.journal.open_operation() is None), machine.tail()
        assert machine.containers[V1].status == "running"


def test_a_new_version_that_this_one_can_not_start_is_not_tried_forever() -> None:
    with Machine() as machine:
        install(machine)
        machine.run(5)
        op = replacement(State.REQUESTED)
        op.new.spec["privileged"] = True
        journal = machine.context(V1).journal
        journal.create(op)
        assert machine.run(300, lambda: journal.open_operation() is None), machine.tail()
        [reason] = [read_json(p)["reason"] for p in (machine.state / "ops").glob("0002-*")]
        assert "privileged" in reason
        assert machine.containers[V1].starts == 1


def test_a_failed_agent_that_already_has_its_final_policy_loses_it(machine: Machine) -> None:
    """That is how a crash of the updater just before `kept` can leave it. A reboot must not bring it back."""
    op_id = "0002-00000002"
    new, old = side(container_name("agent", op_id), 2), side(V1, 1)
    helper = Side(container_name("updater", op_id), old.image, old.version, UPDATER.to_json())
    op = Operation(op_id, old, new, helper, state=State.RESTORING, reason="no proof")
    context = machine.context(helper.container)

    def restore() -> None:
        context.journal.create(op)
        make(context, helper, "always")
        context.docker.start(helper.container)
        turn_off(context, V1, None)
        make(context, new, "always")
        context.docker.start(new.container)
        updater.restore(context, op)

    # The old agent of this machine does nothing, so the test gives its proof, once it runs again.
    machine.timeline.after(20, lambda: write_proof(machine.state, V1, context.space))
    machine.command(restore)
    assert op.state == State.RESTORED
    seen = {name: (machine.containers[name].status, machine.containers[name].policy) for name in (new.container, V1)}
    assert seen == {new.container: ("exited", "no"), V1: ("running", "always")}
    assert (machine.state / "logs" / f"{new.container}.log").exists()
    assert machine.wrong == []


def test_the_reserve_comes_back_when_nothing_is_going_on() -> None:
    with Machine() as machine:
        install(machine)
        machine.run(5)
        space = machine.context(V1).space
        machine.disk.fill()
        machine.run(5)
        assert not space.has_reserve()
        machine.disk.empty()
        machine.run(limits.REFILL_AFTER - 10)
        assert not space.has_reserve()
        machine.run(30)
        assert space.has_reserve()
