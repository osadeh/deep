"""The simulator gives the contract's answers, so that it isn't kinder than Docker. And so does the pretend Docker with
which a new version rehearses, as far as it goes."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from deep.core.docker import Docker
from deep.rehearsal import pretend as rehearsal
from tests import docker_contract
from tests.docker_contract import ENGINES, IMAGE, QUESTIONS, World
from tests.unit.engine import Disk, Engine, Image, Programs, SimDocker, Timeline


class SimWorld:
    def __init__(self, engine: str) -> None:
        self.engine = engine
        self.timeline = Timeline()
        self.sim = Engine(engine, self.timeline, Disk(), Programs(self.timeline))
        self.sim.images[IMAGE] = Image("sha256:deep")
        self.docker: Docker = SimDocker(self.sim.request, "test")

    def foreign(self, name: str) -> None:
        other = SimDocker(self.sim.request, "other")
        other.create(name, docker_contract.body())
        other.start(name)
        self.sim.containers[name].config["Labels"] = {}

    def fill_disk(self) -> None:
        self.sim.disk.fill()

    def empty_disk(self) -> None:
        self.sim.disk.empty()

    def crash(self, name: str) -> None:
        self.sim.crash(self.sim.containers[name])

    def reboot(self, comes_up: bool = True) -> None:
        self.sim.reboot()
        assert self.eventually(self.docker.answers) == comes_up

    def restart_docker(self, live_restore: bool = False) -> None:
        self.sim.restart(live_restore)
        assert self.eventually(self.docker.answers)

    def eventually(self, condition: Callable[[], bool]) -> bool:
        return self.timeline.run(30, condition)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("question", QUESTIONS)
def test_the_simulator_gives_the_contracts_answer(engine: str, question: str) -> None:
    docker_contract.check(SimWorld(engine), question)


# The pretend Docker of the rehearsal. It has no disk, no crashes and no reboots.

REHEARSED = [
    "create_again",
    "create_with_a_name_that_is_taken",
    "create_from_a_missing_image",
    "find_lists_what_does_not_run_too",
    "start_and_stop_twice",
    "what_does_not_exist",
    "remove_only_what_is_stopped",
]


@pytest.fixture
def pretend(tmp_path: Path) -> Docker:
    return rehearsal.PretendDocker(tmp_path, "test", {IMAGE: rehearsal.Image.GOOD}, lambda name: None)


@pytest.mark.parametrize("question", REHEARSED)
def test_the_pretend_docker_gives_the_contracts_answer(pretend: Docker, question: str) -> None:
    def foreign(name: str) -> None:
        """Without a label, which Deep's client would add."""
        with pretend._request("POST", f"/v1.44/containers/create?name={name}", docker_contract.body()):
            pass
        with pretend._request("POST", f"/v1.44/containers/{name}/start"):
            pass

    world = SimpleNamespace(engine="28", docker=pretend, foreign=foreign)
    docker_contract.check(cast(World, world), question)


def test_the_pretend_docker_does_not_guess(pretend: Docker) -> None:
    """Whoever needs another kind of request has to teach it. An error of Docker would be tried again instead."""
    docker_contract.make(cast(World, SimpleNamespace(docker=pretend)), "box")
    with pytest.raises(NotImplementedError):
        pretend.pull("deep:2")
    with pytest.raises(NotImplementedError), pretend._request("POST", "/v1.44/containers/box/pause"):
        pass
