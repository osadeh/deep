"""Asks the running agent for an upgrade. For tests, until the server does it."""

from deep.core import limits
from deep.core.containers import read_current
from deep.core.journal import Operation, OperationOpen, Side
from deep.core.lock import Lock
from deep.core.spec import AGENT, UPDATER, container_name
from deep.core.steps import Context


def request_upgrade(context: Context, image: str, version: str) -> Operation:
    """Writes an operation in `requested` and returns it; the running agent notices it.

    The old side is `current` in current.json. The new one is deep-agent-<op> with the given image and version and the
    spec AGENT; the updater is deep-updater-<op> with the old side's image and version and the spec UPDATER.
    Locks: expects none; takes `lock` within REQUEST_WITHIN and releases it. Raises OperationOpen, also if it can't get
    the lock, and Damaged, NewerFormat, NoRoom or another OSError. Doesn't talk to Docker.
    """
    lock = Lock(context.state / "lock")
    if not lock.acquire(limits.REQUEST_WITHIN, context.clock):
        raise OperationOpen("Deep is busy with something else")
    try:
        old, _ = read_current(context.state)
        op_id = context.journal.new_id()
        new = Side(container_name("agent", op_id), image, version, AGENT.to_json())
        updater = Side(container_name("updater", op_id), old.image, old.version, UPDATER.to_json())
        op = Operation(op_id, old, new, updater)
        context.journal.create(op)
        return op
    finally:
        lock.release()
