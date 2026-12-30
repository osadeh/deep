"""The first agent, however often the installer is interrupted and repeated."""

import json
import re
from collections.abc import Iterator
from itertools import count
from pathlib import Path

import pytest

from deep.agent.bootstrap import bootstrap
from deep.core import limits
from deep.core.docker import INSTALL_LABEL, Docker
from deep.core.files import Damaged
from deep.core.journal import Journal, NewerFormat, Operation, OperationOpen
from deep.core.lock import Lock, is_alive
from deep.core.space import Space
from deep.core.steps import Final
from tests.unit.engine import Image
from tests.unit.machine import INSTALL, Fault, Killed, Machine
from tests.unit.replacing import V0, V1, foreign, install, side

NAME = re.compile(r"deep-agent-0000-[0-9a-f]{8}")


@pytest.fixture
def machine() -> Iterator[Machine]:
    """With nothing on it."""
    with Machine(idle=True) as machine:
        yield machine


def boot(machine: Machine, image: str = "deep:v1") -> str:
    def connect(install_id: str) -> Docker:
        machine.installs.add(install_id)
        return Docker("simulated", install_id)

    return machine.command(lambda: bootstrap(image, machine.state, connect, machine.clock))


def installed(machine: Machine, name: str) -> None:
    """All that a first installation has to leave."""
    state = machine.state
    [container] = machine.containers.values()
    assert (container.name, container.status, container.policy) == (name, "running", "always")
    assert NAME.fullmatch(name)
    data = json.loads((state / "install.json").read_text())
    assert data == {"format": 1, "install": container.labels[INSTALL_LABEL]}
    assert len(data["install"]) >= 8
    current = json.loads((state / "current.json").read_text())
    assert (current["format"], current["previous"]) == (1, None)
    assert (current["current"]["container"], current["current"]["image"]) == (name, "sha256:v1")
    assert current["current"]["version"] == "1.0.0"
    assert Space(state).has_reserve()
    assert Journal(state, Space(state)).open_operation() is None
    assert all((state / folder).is_dir() for folder in ("ops", "alive", "proofs", "logs"))
    assert is_alive(state, name)
    assert not Lock(state / "lock").held()


def test_a_new_machine(machine: Machine) -> None:
    installed(machine, boot(machine))
    modes = {p.name: p.stat().st_mode & 0o777 for p in machine.state.iterdir() if p.is_dir()}
    assert set(modes.values()) == {0o700}, "nobody else may read it"


def test_the_image_is_downloaded_if_it_is_missing(machine: Machine) -> None:
    machine.engine.registry["deep:v1"] = machine.engine.images.pop("deep:v1")
    installed(machine, boot(machine))


def test_again_changes_nothing(machine: Machine) -> None:
    name = boot(machine)
    before = {p: p.read_bytes() for p in machine.state.glob("*.json")}
    starts = machine.containers[name].starts
    assert boot(machine, "deep:v2") == name, "installing isn't upgrading"
    installed(machine, name)
    assert {p: p.read_bytes() for p in machine.state.glob("*.json")} == before
    assert machine.containers[name].starts == starts


def test_killed_after_every_change_and_repeated() -> None:
    for at in count(1):
        with Machine(idle=True, faults=(Fault("kill", at),)) as machine:
            machine.counting = machine.counting_commands = True
            try:
                boot(machine)
            except Killed:
                machine.counting = False
                installed(machine, boot(machine))
                continue
            assert at > 10, "it was killed at every change before this one"
            return


@pytest.mark.parametrize("gone", [False, True])
def test_after_an_upgrade_it_starts_the_agent_that_is_current(machine: Machine, gone: bool) -> None:
    install(machine)
    machine.run(5)
    if gone:
        machine.engine.delete(machine.containers[V1])
    else:
        machine.command(lambda: machine.docker().set_restart(V1, "no"))
        machine.command(lambda: machine.docker().stop(V1, 0))
    assert boot(machine, "deep:v0") == V1
    assert (machine.containers[V1].status, machine.containers[V1].policy) == ("running", "always")
    assert machine.containers[V1].image.id == "sha256:v1"
    assert machine.containers[V0].status == "exited"
    assert foreign(machine) == []


def test_not_during_an_upgrade(machine: Machine) -> None:
    install(machine)
    machine.run(5)
    one = side(V1, 1)
    machine.context(V1).journal.create(Operation("0002-00000002", one, one, one))
    before = len(machine.log)
    with pytest.raises(OperationOpen):
        boot(machine)
    assert not [line for line in machine.log[before:] if "containers/" in line]


def test_an_image_without_a_version_is_refused(machine: Machine) -> None:
    class Nameless(Image):
        def described(self) -> dict[str, object]:
            return {"Id": self.id, "Config": {"Env": ["PATH=/bin"], "Entrypoint": None, "Cmd": None}}

    machine.engine.images["other:1"] = Nameless("sha256:other")
    with pytest.raises(Final):
        boot(machine, "other:1")
    assert machine.containers == {}
    installed(machine, boot(machine))


def test_an_agent_that_does_not_come_to_life(machine: Machine) -> None:
    began = machine.timeline.now
    with pytest.raises(Final):
        boot(machine, "deep:hang")
    assert limits.READY_WITHIN <= machine.timeline.now - began < 2 * limits.READY_WITHIN
    assert not Lock(machine.state / "lock").held()


@pytest.mark.parametrize(("text", "error"), [("", Damaged), ('{"format": 2, "install": "x"}', NewerFormat)])
@pytest.mark.parametrize("file", ["install.json", "current.json"])
def test_what_it_can_not_read_it_does_not_replace(
    machine: Machine, file: str, text: str, error: type[Exception]
) -> None:
    install(machine)
    path = machine.state / file
    path.write_text(text)
    with pytest.raises(error):
        boot(machine)
    assert path.read_text() == text
    assert {n for n, c in machine.containers.items() if c.labels.get(INSTALL_LABEL) == INSTALL} == {V0, V1}


def test_a_full_disk(machine: Machine, tmp_path: Path) -> None:
    machine.disk.greedy = True
    with pytest.raises(OSError, match=r"full|room|space"):
        boot(machine)
    assert machine.containers == {}
    machine.disk.greedy = False
    installed(machine, boot(machine))
