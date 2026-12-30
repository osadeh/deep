"""The main loop that agent and updater share: live only once, act when the journal says so, and don't give up."""

import traceback
from typing import Protocol

from deep.core import limits
from deep.core.docker import DockerUnreachable
from deep.core.journal import Operation
from deep.core.lock import Lock, alive_lock
from deep.core.proof import clear_proof
from deep.core.steps import Context, wait_for_docker


class Role(Protocol):
    """What an agent or updater does. `op` is the open operation. Whatever it raises, it is called again later."""

    def may_act(self, op: Operation | None) -> bool:
        """Whether it is this one's turn."""

    def act(self, op: Operation | None) -> None:
        """Called with `lock`, after reading the journal again."""

    def stand_by(self, op: Operation | None) -> None:
        """Called without `lock`, while it isn't this one's turn."""

    def on_trial(self, op: Operation | None) -> bool:
        """Whether nobody would start it again if it ended by itself."""


def live(context: Context, role: Role) -> int:
    """Takes the alive lock, deletes the proof of an earlier life, and then looks at the journal every LOOK_EVERY.

    Unexpected exceptions are printed, and it starts over from the journal after UNEXPECTED_AFTER: on a full disk an
    exit can be final. While Docker doesn't answer it waits as wait_for_docker() says, and never ends on trial.
    SystemExit passes through. It waits with context.clock only.
    Locks: expects none, and holds `lock` only during act(). Returns an exit code only if its alive lock is taken,
    because then it runs already.
    """
    alive, lock = alive_lock(context.state, context.container), Lock(context.state / "lock")
    begun = silent = False
    said = ""
    while True:
        pause = limits.LOOK_EVERY
        try:
            if not alive.acquire(limits.READY_WITHIN, context.clock):
                return 1
            if not begun:
                clear_proof(context.state, context.container)
                begun = True
            if silent:
                wait_for_docker(context, lambda: not role.on_trial(context.journal.open_operation()))
                silent = False
            op = context.journal.open_operation()
            if not role.may_act(op):
                role.stand_by(op)
            elif lock.acquire(0, context.clock):
                op = context.journal.open_operation()
                if role.may_act(op):
                    role.act(op)
        except Exception as e:
            silent = silent or isinstance(e, DockerUnreachable)
            if repr(e) != said:  # the same one may come for days
                said = repr(e)
                traceback.print_exc()
            pause = limits.UNEXPECTED_AFTER
        finally:
            lock.release()
        context.clock.sleep(pause)
