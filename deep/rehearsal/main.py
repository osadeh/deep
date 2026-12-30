"""Shows that this version can be replaced by the next one, before anybody depends on it. A new agent on trial runs this
as its child.

If a version were kept whose own part in an upgrade is broken, no later version could ever be installed from the UI, or
the way back from a bad one would be missing.
"""

import traceback
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from deep.agent.main import Agent
from deep.core.clock import Clock
from deep.core.containers import read_current, write_current
from deep.core.docker import SOCKET, Docker
from deep.core.journal import Journal, Operation, Result, Side, State
from deep.core.life import Role
from deep.core.lock import Lock, alive_lock, is_alive
from deep.core.proof import read_proof
from deep.core.space import Watch
from deep.core.spec import AGENT, STATE, UPDATER, container_name, to_docker
from deep.core.steps import Context, make_context, read_install
from deep.rehearsal.pretend import AmpleSpace, Image, JumpingClock, PretendDocker
from deep.updater.main import Updater, run

OLD, NEW = "0000-ffffffff", "0001-ffffffff"  # invented
NO_IMAGE = f"sha256:{'0' * 64}"
ROUNDS = 50  # a replacement needs only a few
RESULTS = {Image.GOOD: Result.UPGRADED, Image.MUTE: Result.ROLLED_BACK, Image.REFUSING: Result.NOT_STARTED}


class Enough(BaseException):
    """It has stood by once. Not an Exception, so that the main loop doesn't handle it."""


class Once(Clock):
    def sleep(self, seconds: float) -> None:
        raise Enough


def rehearse(state: Path = Path(STATE), socket_path: str = SOCKET) -> int:
    """This version's updater stands by once, with the real Docker. Then its agent and updater replace an agent on a
    pretend machine, once by each kind of next version. Returns the exit code, and prints what went wrong.

    It changes nothing outside a temporary folder: the state folder is only read for the installation's ID.
    """
    return _stand_by(state, socket_path) or int(any(_replace(kind) for kind in Image))


def _stand_by(state: Path, socket_path: str) -> int:
    """Runs the updater until it waits for the first time, on a journal of its own in `preparing`. Then it has to have
    written its proof, for which it asks Docker. The updater itself prints what went wrong.

    In the invented operation the old agent is alive, so there is nothing to do. Even if the updater took it for dead,
    its image doesn't exist.
    """
    with TemporaryDirectory() as folder:
        scratch = Path(folder)
        op = _invent(scratch, NO_IMAGE, NO_IMAGE)
        install = read_install(state)
        context = make_context(op.updater.container, install, scratch, Docker(socket_path, install), Once())
        context.journal.create(op)
        context.journal.set_state(op, State.PREPARING)
        alive = alive_lock(scratch, op.old.container)
        alive.acquire(0, context.clock)
        waits = False
        try:
            run(context)
        except Enough:
            waits = True
        except SystemExit as e:  # its code may be 0, which would mean yes
            print(_describe(e))
        finally:
            alive.release()
        if not waits or not read_proof(scratch, op.updater.container):
            print("the updater of this version doesn't work")
            return 1
    return 0


def _replace(kind: Image) -> int:
    """One replacement on a pretend machine, in which this version's code acts for the old agent, the updater and the
    new agent. Each stands by once when it starts, and then acts when it is its turn. Returns 0 if everything ends as it
    has to for this kind of next version, and otherwise prints in a few lines what doesn't.
    """
    with TemporaryDirectory() as folder:
        scratch = Path(folder)
        op = _invent(scratch, "sha256:old", "new")
        old, new = op.old, op.new
        clock, space = JumpingClock(), AmpleSpace(scratch)
        journal, lock = Journal(scratch, space), Lock(scratch / "lock")
        write_current(scratch, old, None, space)
        roles: dict[str, Role] = {}

        def started(name: str) -> None:
            roles[name].stand_by(journal.open_operation())

        wrong = []
        with closing(PretendDocker(scratch, "rehearsal", {"old": Image.GOOD, "new": kind}, started)) as docker:
            context = Context(old.container, "rehearsal", scratch, docker, journal, space, Watch(space, clock), clock)
            roles[old.container] = Agent(context)
            roles[op.updater.container] = Updater(replace(context, container=op.updater.container))
            roles[new.container] = Agent(replace(context, container=new.container))
            docker.create(old.container, to_docker(AGENT, old.container, old.image, old.version, "always"))
            try:
                docker.start(old.container)
                journal.create(op)
                for name, role in [*roles.items()] * ROUNDS:
                    there = journal.open_operation()
                    if there is None:
                        break
                    op = there
                    if is_alive(scratch, name) and role.may_act(op) and lock.acquire(0, clock):
                        try:
                            role.act(op)
                        finally:
                            lock.release()
            except (Exception, SystemExit) as e:  # whatever it is, this version can't be kept, and the log says why
                wrong.append(_describe(e))

        if op.result != RESULTS[kind]:
            wrong.append(f"the result isn't {RESULTS[kind]}")
        on, off = "running with policy always", "exited with policy no"
        expected = {old.container: off, new.container: on} if kind == Image.GOOD else {old.container: on}
        found = _containers(docker)
        for name in sorted({name for name, _ in found.items() ^ expected.items()}):
            wrong.append(f"{name} is {found.get(name, 'missing')}, not {expected.get(name, 'missing')}")
        if read_current(scratch) != ((op.new, op.old) if kind == Image.GOOD else (old, None)):
            wrong.append("current.json names the wrong agents")
        if not wrong:
            return 0

        print(f"this version can't handle a next version that is {kind}:")
        print(*wrong, sep="\n")
        print(f"the operation is {op.state}, with result {op.result} and reason {op.reason!r}")
        for step in op.steps:
            if step.error:
                print(f"step {step.name}: {step.error!r}")
        return 1


def _describe(e: BaseException) -> str:
    """In one line, with the place where it was raised."""
    place = traceback.extract_tb(e.__traceback__)[-1]
    return f"{e!r} in {place.filename}:{place.lineno}"


def _invent(scratch: Path, old_image: str, new_image: str) -> Operation:
    """Makes the folders of a state, and an operation for it."""
    for name in ("ops", "alive", "proofs", "logs"):
        (scratch / name).mkdir()
    old = Side(container_name("agent", OLD), old_image, "0", AGENT.to_json())
    new = Side(container_name("agent", NEW), new_image, "0", AGENT.to_json())
    updater = Side(container_name("updater", NEW), old_image, "0", UPDATER.to_json())
    return Operation(NEW, old, new, updater)


def _containers(docker: Docker) -> dict[str, str]:
    """All of them, with status and policy."""
    found = {}
    for listed in docker.find({}):
        there = docker.inspect(listed["Id"])
        assert there
        policy = there["HostConfig"]["RestartPolicy"]["Name"]
        found[there["Name"].removeprefix("/")] = f"{there['State']['Status']} with policy {policy}"
    return found
