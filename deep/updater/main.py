"""Replaces the agent, checks the new one, and brings the old one back if it fails."""

from deep.core import limits
from deep.core.clock import Deadline
from deep.core.containers import revive, set_policy, turn_off, turn_on
from deep.core.docker import DockerError, DockerUnreachable
from deep.core.files import write_atomic
from deep.core.journal import Operation, State
from deep.core.life import live
from deep.core.lock import is_alive
from deep.core.proof import clear_proof, read_proof, wait_for_proof, write_proof
from deep.core.steps import Context, Final, run_step


def run(context: Context) -> int:
    """The updater's whole life, by live().

    `switching`: switch(). `restoring`: restore(). `attention`: when it starts and then every ATTENTION_EVERY, set
    `restoring`, then restore().
    Otherwise it stands by: in `preparing`, `kept` and `restored` it calls watch_agent(), and then it writes its proof,
    if Docker answers. An operation with another updater is none of its business.

    Locks and errors: those of live().
    """
    return live(context, Updater(context))


class Updater:
    def __init__(self, context: Context) -> None:
        self._context = context
        self._next_restore = Deadline(context.clock, 0)  # in `attention`
        self._next_watch = Deadline(context.clock, 0)

    def may_act(self, op: Operation | None) -> bool:
        if op is None or op.updater.container != self._context.container:
            return False
        again = op.state == State.ATTENTION and self._next_restore.passed()
        return again or op.state in (State.SWITCHING, State.RESTORING)

    def act(self, op: Operation | None) -> None:
        assert op
        if op.state == State.SWITCHING:
            switch(self._context, op)
            return
        if op.state == State.ATTENTION:
            self._context.journal.set_state(op, State.RESTORING)
        # A step without tries left goes to `attention` at once, and then this life hasn't tried anything yet.
        tried = all(s.tries < limits.TRIES_RESTORING for s in op.steps)
        restore(self._context, op)
        if tried:
            self._next_restore = Deadline(self._context.clock, limits.ATTENTION_EVERY)

    def stand_by(self, op: Operation | None) -> None:
        context = self._context
        if op is None or op.updater.container != context.container:
            return
        if self._next_watch.passed():
            self._next_watch = Deadline(context.clock, limits.REVIVE_EVERY)
            watch_agent(context, op)
        if not read_proof(context.state, context.container):
            context.docker.version()
            write_proof(context.state, context.container, context.space)

    def on_trial(self, op: Operation | None) -> bool:
        return False


def switch(context: Context, op: Operation) -> None:
    """The steps retire-old, start-new, prove and keep, always from the first one. Returns with op `kept` or
    `restoring`.

    Locks: expects `lock`, which stays with the caller. A Final becomes `restoring` with its reason. Raises SystemExit
    as run_step() does, and NoRoom or another OSError if the journal can't be written outside a step.
    """
    old, new = op.old.container, op.new.container

    def start_new() -> None:
        if not is_alive(context.state, new):
            clear_proof(context.state, new)
            context.docker.start(new)

    def ended(was_alive: bool) -> None:
        there = context.docker.inspect(new)
        if there and there["HostConfig"]["RestartPolicy"]["Name"] == "always":
            return  # it passed before the updater was interrupted, so Docker starts it again; it has until the deadline
        if was_alive or (there and there["State"]["Status"] == "exited"):
            raise Final(f"{new} ended by itself")

    def prove(deadline: Deadline) -> None:
        try:
            wait_for_proof(context, new, deadline, limits.PROVE_STEADY, ended)
        except TimeoutError as e:
            raise Final(str(e)) from e

    try:
        run_step(context, op, "retire-old", lambda: turn_off(context, old, successor=new))
        run_step(context, op, "start-new", start_new)
        deadline = Deadline(context.clock, limits.PROVE_WITHIN)  # earlier pauses don't count
        run_step(context, op, "prove", lambda: prove(deadline), deadline)
        run_step(context, op, "keep", lambda: set_policy(context, new, "always"))
    except Final as e:
        context.journal.set_state(op, State.RESTORING, e.reason)
        return
    context.journal.set_state(op, State.KEPT)


def restore(context: Context, op: Operation) -> None:
    """The steps stop-new, start-old and check-old, always from the first one. Returns with op `restored` or
    `attention`.

    stop-new saves the end of the new agent's log as logs/<container>.log, if it can. check-old turns the old agent on
    again whenever it isn't alive.
    Locks: expects `lock`, which stays with the caller. A Final becomes `attention`. The operation's reason stays why
    the new version failed; why the way back failed is in the step. Raises what switch() raises.
    """
    old, new = op.old, op.new.container

    def stop_new() -> None:
        try:
            log = context.docker.logs(new, limits.LOG_LINES, limits.ANSWER_WITHIN).encode()[-limits.LOG_SIZE :]
            write_atomic(context.state / "logs" / f"{new}.log", log, context.space)
        except (DockerError, DockerUnreachable, OSError) as e:  # the way back may not depend on it
            print(f"The log of {new} isn't saved: {e}")
        turn_off(context, new, successor=old.container)

    def start_old() -> None:
        if not is_alive(context.state, old.container):
            clear_proof(context.state, old.container)
        turn_on(context, old)

    def check_old() -> None:
        deadline = Deadline(context.clock, limits.PROVE_WITHIN)
        wait_for_proof(context, old.container, deadline, limits.PROVE_STEADY, revive(context, old))
        set_policy(context, old.container, "always")

    try:
        run_step(context, op, "stop-new", stop_new)
        run_step(context, op, "start-old", start_old)
        run_step(context, op, "check-old", check_old)
    except Final:
        context.journal.set_state(op, State.ATTENTION)
        return
    context.journal.set_state(op, State.RESTORED)


def watch_agent(context: Context, op: Operation) -> None:
    """Looks once, and turns on the agent whose turn it is if it isn't alive: the old one in `preparing` and
    `restored`, the new one in `kept`.

    Locks: expects `lock` not to be held by the caller, because that agent needs it. Raises what turn_on() raises; the
    caller calls it again after REVIVE_EVERY.
    """
    acting = {State.PREPARING: op.old, State.KEPT: op.new, State.RESTORED: op.old}.get(op.state)
    if acting and not is_alive(context.state, acting.container):
        turn_on(context, acting)
