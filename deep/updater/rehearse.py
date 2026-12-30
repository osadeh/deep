"""Shows that this version's updater works, before anybody depends on it. A new agent on trial runs this as its child.

If a version with a broken updater were kept, no later version could ever be installed from the UI.
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from deep.core.clock import Clock
from deep.core.docker import SOCKET, Docker
from deep.core.journal import Operation, Side, State
from deep.core.lock import alive_lock
from deep.core.proof import read_proof
from deep.core.spec import AGENT, STATE, UPDATER, container_name
from deep.core.steps import make_context, read_install
from deep.updater.main import run

OLD, NEW = "0000-ffffffff", "0001-ffffffff"  # invented
NO_IMAGE = f"sha256:{'0' * 64}"


class Enough(BaseException):
    """It has stood by once. Not an Exception, so that the main loop doesn't handle it."""


class Once(Clock):
    def sleep(self, seconds: float) -> None:
        raise Enough


def rehearse(state: Path = Path(STATE), socket_path: str = SOCKET) -> int:
    """Runs the updater until it waits for the first time, on a journal of its own in `preparing`. Then it has to have
    written its proof, for which it asks Docker. Returns the exit code; the updater itself prints what went wrong.

    It changes nothing: the state folder is only read for the installation's ID, and in the invented operation the old
    agent is alive, so there is nothing to do. Even if the updater took it for dead, its image doesn't exist.
    """
    with TemporaryDirectory() as folder:
        scratch = Path(folder)
        for name in ("ops", "alive", "proofs", "logs"):
            (scratch / name).mkdir()
        old, new = (Side(container_name("agent", i), NO_IMAGE, "0", AGENT.to_json()) for i in (OLD, NEW))
        updater = Side(container_name("updater", NEW), NO_IMAGE, "0", UPDATER.to_json())
        docker = Docker(socket_path, read_install(state))
        context = make_context(updater.container, read_install(state), scratch, docker, Once())
        op = Operation(NEW, old, new, updater)
        context.journal.create(op)
        context.journal.set_state(op, State.PREPARING)
        alive = alive_lock(scratch, old.container)
        alive.acquire(0, context.clock)
        try:
            run(context)
        except Enough:
            pass
        finally:
            alive.release()
        if not read_proof(scratch, updater.container):
            print("the updater of this version doesn't work")
            return 1
    return 0
