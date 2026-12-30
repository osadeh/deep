"""The simulator gives the contract's answers, so that it isn't kinder than Docker."""

from collections.abc import Callable

import pytest

from deep.core.docker import Docker
from tests import docker_contract
from tests.docker_contract import ENGINES, IMAGE, QUESTIONS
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
