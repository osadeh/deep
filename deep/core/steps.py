"""What agent and updater work with, and the one rule for errors in a step."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from deep.core import limits
from deep.core.clock import Clock, Deadline
from deep.core.docker import SOCKET, Docker, DockerError, DockerUnreachable, NameBusy, NameTaken
from deep.core.files import Damaged
from deep.core.journal import Journal, Operation, State, Status, read_versioned
from deep.core.space import NoRoom, Space, Watch
from deep.core.spec import STATE


class Final(Exception):
    """The step can't succeed, so it isn't tried again. An action raises it, and run_step() does after the last try."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Context:
    """One agent or updater, on one machine."""

    container: str  # its own name, from DEEP_CONTAINER
    install: str  # the ID in install.json, and the value of INSTALL_LABEL
    state: Path
    docker: Docker
    journal: Journal
    space: Space
    watch: Watch
    clock: Clock


def make_context(container: str, install: str, state: Path, docker: Docker, clock: Clock) -> Context:
    space = Space(state)
    return Context(container, install, state, docker, Journal(state, space), space, Watch(space, clock), clock)


def open_context(state: Path = Path(STATE), socket_path: str = SOCKET) -> Context:
    """Reads install.json ({"format": 1, "install": ID}) and DEEP_CONTAINER, and starts nothing.

    Locks: none. Raises FileNotFoundError or Damaged for install.json, NewerFormat if its format is higher, and KeyError
    without DEEP_CONTAINER.
    """
    install = read_install(state)
    return make_context(os.environ["DEEP_CONTAINER"], install, state, Docker(socket_path, install), Clock())


def read_install(state: Path) -> str:
    """The installation's ID. Raises what open_context() raises for install.json."""
    path = state / "install.json"
    install = read_versioned(path).get("install")
    if not isinstance(install, str) or not install:
        raise Damaged(f"{path} is damaged: install is {install!r}")
    return install


def run_step(
    context: Context, op: Operation, name: str, action: Callable[[], None], deadline: Deadline | None = None
) -> None:
    """Journals the step, acts and journals the end, again and again by the plan's error rule, until the action
    succeeds.

    Every try is begin(), action(), then finish() or fail(). The action looks at the actual state first, so it may run
    any number of times; after a pause it runs again within the same try. The number of tries follows from op.state when
    it is called; in `kept` and `restored` there is no limit. Between tries it waits for RETRY_AFTER, in `restoring` for
    RESTORE_AFTER. The deadline, if there is one, belongs to the action and stands still during a pause. Waiting is done
    with context.clock only.

    Locks: expects `lock`, and keeps it, also during a pause. Raises Final if the action does, for NameTaken, and when
    there are no tries left; the step is then journaled as failed. Raises SystemExit as wait_for_docker() does;
    that doesn't cost a try.
    Exceptions other than OSError, DockerError and DockerUnreachable pass through, and so does an OSError from writing
    the journal, except NoRoom, which is a pause.
    """
    journal = context.journal
    limit = {
        State.PREPARING: limits.TRIES_PREPARING,
        State.SWITCHING: limits.TRIES_SWITCHING,
        State.RESTORING: limits.TRIES_RESTORING,
    }.get(op.state)
    while limit is None or op.tries(name) < limit:
        _write(context, deadline, lambda: journal.begin(op, name))
        try:
            error = _try(context, deadline, action)
        except SystemExit as e:
            if e.code == limits.EXIT_FOR_RESTART:
                _write(context, deadline, lambda: journal.take_back(op, name))
            raise
        if error is None:
            _write(context, deadline, lambda: journal.finish(op, name))
            return
        _fail(context, deadline, op, name, str(error))
        if isinstance(error, Final | NameTaken):
            raise Final(str(error)) from error
        if limit is None or op.tries(name) < limit:
            context.clock.sleep(_retry_after(op, name))
    step = next(s for s in op.steps if s.name == name)
    reason = step.error or f"{name} was interrupted {step.tries} times"
    if step.status != Status.FAILED:
        _fail(context, deadline, op, name, reason)
    raise Final(reason)


def wait_for_docker(context: Context, may_end: Callable[[], bool] = lambda: True) -> None:
    """Returns when Docker answers. After PAUSE_LONGEST it raises SystemExit(EXIT_FOR_RESTART), because only a restart
    mounts a fresh socket. Not while there is too little room to be started again, nor while may_end() says no.
    """
    longest = Deadline(context.clock, limits.PAUSE_LONGEST)
    while True:
        context.clock.sleep(limits.PAUSE_CHECK_EVERY)
        if context.docker.answers(limits.ANSWER_WITHIN):
            return
        if longest.passed() and may_end() and _has_room(context):
            raise SystemExit(limits.EXIT_FOR_RESTART)


def _retry_after(op: Operation, name: str) -> float:
    if op.state != State.RESTORING:
        return limits.RETRY_AFTER
    return limits.RESTORE_AFTER[min(op.tries(name), len(limits.RESTORE_AFTER)) - 1]


def _try(context: Context, deadline: Deadline | None, action: Callable[[], None]) -> Exception | None:
    """Acts until it succeeds, or until this try has failed. Returns why."""
    busy = 0
    while True:
        try:
            action()
            return None
        except (Final, NameTaken) as e:
            return e
        except NameBusy as e:
            if busy == limits.BUSY_TRIES:
                return e
            busy += 1
            context.clock.sleep(limits.BUSY_AFTER)
        except (DockerError, DockerUnreachable, OSError) as e:
            if isinstance(e, DockerUnreachable) and not context.docker.answers(limits.ANSWER_WITHIN):
                _pause(deadline, lambda: wait_for_docker(context))
            elif not _has_room(context):
                _pause(deadline, lambda: _wait_for_room(context))
            else:
                return e


def _fail(context: Context, deadline: Deadline | None, op: Operation, name: str, error: str) -> None:
    _write(context, deadline, lambda: context.journal.fail(op, name, error))


def _write(context: Context, deadline: Deadline | None, write: Callable[[], None]) -> None:
    """Nothing goes on before it is in the journal."""
    while True:
        try:
            return write()
        except NoRoom:
            _pause(deadline, lambda: _wait_for_room(context))


def _pause(deadline: Deadline | None, wait: Callable[[], None]) -> None:
    if deadline:
        deadline.pause()
    wait()
    if deadline:
        deadline.resume()


def _wait_for_room(context: Context) -> None:
    while True:
        context.clock.sleep(limits.PAUSE_CHECK_EVERY)
        if _has_room(context):
            return


def _has_room(context: Context) -> bool:
    """For Docker to start a container. Releases the reserve if that is needed."""
    try:
        context.space.need(limits.START_ROOM)
    except NoRoom:
        return False
    return True
