"""An agent shows that it works, and a new one also that it could install the next version."""

import shutil

from deep.core.containers import read_current, run_child
from deep.core.journal import Journal, Operation, State
from deep.core.lock import Lock
from deep.core.proof import read_proof, write_proof
from deep.core.steps import Context, Final


def prove(context: Context, op: Operation) -> None:
    """Tries once, and writes the proof if everything passes. If the proof is already there, it does nothing.

    The old agent: the journal can be read and Docker answers. The new one also: current.json can be read, `lock` is
    held by someone, a scratch journal can be written, read and deleted, and run_child() works, in which this version
    rehearses its own replacement: after `kept` there is no way back. It changes nothing in the operation's journal.
    Locks: expects its own alive lock, and `lock` not to be held by the caller. Raises Final if a check says no, and
    DockerError, DockerUnreachable, OSError, Damaged or NewerFormat; the caller calls it again in every case, because
    only the updater decides that it failed.
    """
    if read_proof(context.state, context.container):
        return
    context.docker.version()
    context.journal.open_operation()
    if context.container == op.new.container:
        read_current(context.state)
        if not Lock(context.state / "lock").held():
            raise Final("nobody holds the lock, although the updater should")
        _write_a_journal(context, op)
        run_child(context, op)
    write_proof(context.state, context.container, context.space)


def _write_a_journal(context: Context, op: Operation) -> None:
    folder = context.state / "rehearsal"
    (folder / "ops").mkdir(mode=0o700, parents=True, exist_ok=True)  # it may be left from an earlier try
    try:
        journal = Journal(folder, context.space)
        written = Operation(op.id, op.old, op.new, op.updater)
        journal.create(written)
        journal.set_state(written, State.PREPARING)
        journal.begin(written, "rehearsal")
        if journal.open_operation() != written:
            raise Final("a journal reads differently from how it was written")
    finally:
        shutil.rmtree(folder)
