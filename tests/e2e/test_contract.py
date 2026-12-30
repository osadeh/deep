"""Real Docker gives the contract's answers. If that ends, the simulator is wrong too, and so may be the upgrade."""

import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingUnixStreamServer
from threading import Thread

import pytest

from deep.core.docker import Docker
from tests import docker_contract
from tests.docker_contract import QUESTIONS
from tests.e2e.rig import BALLAST, ENGINE, IMAGE, Rig, RigError, host, host_command, wait_for

NOT_STARTED = "failed to start daemon"


@contextmanager
def tunnel(rig: Rig) -> Iterator[str]:
    """A socket on this computer that leads to Docker in the rig, so that Deep's client can be used from here."""
    command = host_command("exec", "-i", rig.name, "docker", "system", "dial-stdio")

    class Connection(BaseRequestHandler):
        def handle(self) -> None:
            subprocess.run(command, stdin=self.request, stdout=self.request, stderr=subprocess.DEVNULL, timeout=120)

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:  # a socket's path has to be short
        path = str(Path(folder) / "docker.sock")
        with ThreadingUnixStreamServer(path, Connection) as server:
            server.daemon_threads = True
            Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            yield path
            server.shutdown()


class RigWorld:
    engine = ENGINE

    def __init__(self, rig: Rig, socket_path: str) -> None:
        self.rig = rig
        self.docker = Docker(socket_path, "test")

    def foreign(self, name: str) -> None:
        self.rig.docker("run", "--detach", f"--name={name}", "--entrypoint=sleep", IMAGE, "infinity")

    def fill_disk(self) -> None:
        self.rig.fill_disk()

    def empty_disk(self) -> None:
        self.rig.sh(f"rm -f {BALLAST} {BALLAST}.rest")

    def crash(self, name: str) -> None:
        self.rig.crash(name)

    def reboot(self, comes_up: bool = True) -> None:
        if comes_up:
            self.rig.reboot()
            return
        before = len(self.rig.log())
        host("kill", self.rig.name)  # rig.reboot() would wait for Docker
        host("start", self.rig.name)
        wait_for("Docker to fail twice", lambda: self.rig.log()[before:].count(NOT_STARTED) >= 2)

    def restart_docker(self, live_restore: bool = False) -> None:
        self.rig.restart_docker(live_restore)

    def eventually(self, condition: Callable[[], bool]) -> bool:
        try:
            return wait_for("an answer", condition, 30)
        except RigError:
            return False


@pytest.mark.parametrize("question", QUESTIONS)
def test_docker_gives_the_contracts_answer(rig: Rig, question: str) -> None:
    with tunnel(rig) as path:
        docker_contract.check(RigWorld(rig, path), question)
