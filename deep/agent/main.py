"""The agent's loop: what it does depends on the journal's state and on which agent it is."""

from deep.agent.prove import prove
from deep.agent.upgrade import finish, give_up, prepare, watch_updater
from deep.core import limits
from deep.core.clock import Deadline
from deep.core.containers import read_current, tidy
from deep.core.journal import Operation, State
from deep.core.life import live
from deep.core.steps import Context

TRIAL = (State.SWITCHING, State.RESTORING)


def run(context: Context) -> int:
    """The agent's whole life, by live(). It does what the journal's state asks for:

    | State | The old agent | The new agent |
    |---|---|---|
    | `requested`, `preparing` | prepare(), or give_up() if there is a reason | waits |
    | `switching`, `restoring` | watch_updater(), prove() until it passes | the same, but proves only in `switching` |
    | `kept` | waits | finish() |
    | `restored` | finish() | waits |
    | `attention`, damaged or newer journal | waits | waits |

    If no operation is open, the current agent calls tidy() once per start, and takes the reserve back when that is due.
    Which one it is, op.old.container, op.new.container and current.json say; any other agent waits and changes nothing.

    Locks and errors: those of live(). The new agent is on trial in `switching` and `restoring`.
    """
    return live(context, Agent(context))


class Agent:
    def __init__(self, context: Context) -> None:
        self._context = context
        self._tidied = False  # since it started
        self._next_watch = Deadline(context.clock, 0)

    def may_act(self, op: Operation | None) -> bool:
        if op is None:
            to_do = not self._tidied or not self._context.space.has_reserve()
            return to_do and self._is_me(read_current(self._context.state)[0].container)
        if op.state in (State.REQUESTED, State.PREPARING, State.RESTORED):
            return self._is_me(op.old.container)
        return op.state == State.KEPT and self._is_me(op.new.container)

    def act(self, op: Operation | None) -> None:
        context = self._context
        if op is None:
            if not self._tidied:
                tidy(context)
                self._tidied = True
            context.watch.refill_if_due(operation_open=False)
        elif op.state in (State.KEPT, State.RESTORED):
            finish(context, op)
        elif op.reason:
            give_up(context, op, op.reason)
        else:
            prepare(context, op)

    def stand_by(self, op: Operation | None) -> None:
        if op is None or op.state not in TRIAL:
            return
        old = self._is_me(op.old.container)
        if not old and not self._is_me(op.new.container):
            return
        if self._next_watch.passed():
            self._next_watch = Deadline(self._context.clock, limits.REVIVE_EVERY)
            watch_updater(self._context, op)
        if old or op.state == State.SWITCHING:
            prove(self._context, op)

    def on_trial(self, op: Operation | None) -> bool:
        return op is not None and op.state in TRIAL and self._is_me(op.new.container)

    def _is_me(self, container: str) -> bool:
        return container == self._context.container
