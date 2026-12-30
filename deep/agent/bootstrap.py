"""The first agent on a machine."""

import json
import secrets
from collections.abc import Callable
from pathlib import Path

from deep.core import limits
from deep.core.clock import Clock, Deadline
from deep.core.containers import read_current, turn_on, write_current
from deep.core.docker import Docker
from deep.core.files import write_atomic
from deep.core.journal import FORMAT, OperationOpen, Side
from deep.core.lock import Lock, is_alive
from deep.core.space import Space
from deep.core.spec import AGENT, container_name
from deep.core.steps import Context, Final, make_context, read_install


def bootstrap(image: str, state: Path, connect: Callable[[str], Docker], clock: Clock) -> str:
    """Installs and starts the first agent, and returns its container's name once it is alive. Safe to repeat.

    In this order: `lock`, install.json with a new ID, the folders ops, alive, proofs and logs, the reserve, the image
    if it is missing, current.json, then the agent. What is already there is kept, so after an upgrade it starts the
    current agent. The first agent is deep-agent-0000-<8 hex digits>; its version is DEEP_VERSION in the image's
    settings. `connect` makes the client for an installation's ID.

    Locks: expects none; takes `lock` within REQUEST_WITHIN and releases it before waiting for the agent. Raises
    OperationOpen if an upgrade is going on or it can't get the lock, Final if the image has no version or the agent
    isn't alive within READY_WITHIN, and Damaged, NewerFormat, OSError, DockerError or DockerUnreachable.
    """
    lock = Lock(state / "lock")
    if not lock.acquire(limits.REQUEST_WITHIN, clock):
        raise OperationOpen("Deep is busy with something else")
    try:
        install = _install(state)
        for folder in ("ops", "alive", "proofs", "logs"):
            (state / folder).mkdir(mode=0o700, exist_ok=True)
        context = make_context("", install, state, connect(install), clock)
        if op := context.journal.open_operation():
            raise OperationOpen(f"operation {op.id} isn't done yet")
        context.space.refill()
        agent = _current(context, image)
        turn_on(context, agent)
    finally:
        lock.release()
    deadline = Deadline(clock, limits.READY_WITHIN)
    while not is_alive(state, agent.container):
        if deadline.passed():
            raise Final(f"{agent.container} doesn't come to life")
        clock.sleep(limits.LOOK_EVERY)
    return agent.container


def _install(state: Path) -> str:
    try:
        return read_install(state)
    except FileNotFoundError:
        install = secrets.token_hex(8)
        data = json.dumps({"format": FORMAT, "install": install})
        write_atomic(state / "install.json", data.encode(), Space(state))
        return install


def _current(context: Context, image: str) -> Side:
    try:
        return read_current(context.state)[0]
    except FileNotFoundError:
        found = context.docker.image(image) or context.docker.pull(image)
    settings = [text for text in found["Config"]["Env"] or [] if text.startswith("DEEP_VERSION=")]
    version = settings[-1].partition("=")[2] if settings else ""
    if not version:
        raise Final(f"{image} isn't an image of Deep: it has no DEEP_VERSION")
    name = container_name("agent", f"0000-{secrets.token_hex(4)}")
    agent = Side(name, found["Id"], version, AGENT.to_json())
    write_current(context.state, agent, None, context.space)
    return agent
