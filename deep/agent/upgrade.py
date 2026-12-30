"""The agent's part in its own replacement: everything before the hand-over, and cleaning up at the end."""

from deep.core import limits
from deep.core.clock import Deadline
from deep.core.containers import make, revive, run_probe, set_policy, tidy, turn_off, turn_on, write_current
from deep.core.docker import DockerError
from deep.core.journal import Operation, State
from deep.core.lock import is_alive
from deep.core.proof import clear_proof, wait_for_proof
from deep.core.space import NoRoom
from deep.core.spec import SpecError
from deep.core.steps import Context, Final, run_step


def prepare(context: Context, op: Operation) -> None:
    """The steps pull, try, create-new, create-updater, start-updater and hand-over, always from the first one, with op
    `requested` or `preparing`. Returns with op `switching` or, through give_up(), `done`.

    pull and hand-over need the room for the rest of the upgrade, and the reserve, which they refill. Too little room is
    a Final there. Only while the disk is so full that the journal can't be written, it is a pause.
    Locks: expects `lock`, which stays with the caller: writing `switching` doesn't release it. Raises SystemExit as
    run_step() does, what give_up() raises, and NoRoom or another OSError if the journal can't be written outside a
    step.
    """
    updater = op.updater

    def pull() -> None:
        image = context.docker.image(op.new.image)
        _need_room(context, limits.MARGIN if image else limits.MARGIN + limits.UPGRADE_ROOM)
        if image is None:
            try:
                image = context.docker.pull(op.new.image)
            except DockerError as e:
                if e.status == 404:
                    raise Final(str(e)) from e
                raise
        if op.new.image != image["Id"]:
            context.journal.set_new_image(op, image["Id"])

    def create_new() -> None:
        try:
            make(context, op.new, "no")
        except SpecError as e:
            raise Final(f"this version can't start the new one: {e}") from e

    def wait_for_updater() -> None:
        deadline = Deadline(context.clock, limits.READY_WITHIN)
        wait_for_proof(context, updater.container, deadline, 0, revive(context, updater))

    def start_updater() -> None:
        if not is_alive(context.state, updater.container):
            clear_proof(context.state, updater.container)
        wait_for_updater()

    def hand_over() -> None:
        wait_for_updater()
        _need_room(context, limits.MARGIN)

    if op.state == State.REQUESTED:
        context.journal.set_state(op, State.PREPARING)
    try:
        run_step(context, op, "pull", pull)
        run_step(context, op, "try", lambda: run_probe(context, op))
        run_step(context, op, "create-new", create_new)
        run_step(context, op, "create-updater", lambda: make(context, updater, "always"))
        run_step(context, op, "start-updater", start_updater)
        run_step(context, op, "hand-over", hand_over)
    except Final as e:
        give_up(context, op, e.reason)
        return
    context.journal.set_state(op, State.SWITCHING)


def give_up(context: Context, op: Operation, reason: str) -> None:
    """Writes the reason, calls tidy(), then writes `done` (not_started). Expects op `preparing`; safe to repeat.

    Locks: expects `lock`. Raises what tidy() and the journal raise; the reason is then on the disk, and the caller goes
    on with give_up() later.
    """
    if op.reason != reason:
        context.journal.set_reason(op, reason)
    tidy(context)
    context.journal.set_state(op, State.DONE)


def watch_updater(context: Context, op: Operation) -> None:
    """Looks once, and turns the updater on if it isn't alive. For any agent that runs in `switching` or `restoring`.

    Locks: expects `lock` not to be held by the caller, because the updater needs it. Raises what turn_on() raises; the
    caller calls it again after REVIVE_EVERY.
    """
    if not is_alive(context.state, op.updater.container):
        turn_on(context, op.updater)


def finish(context: Context, op: Operation) -> None:
    """The step clean, by the winner, and then `done`. In `kept` it writes current.json with op.new as current and
    op.old as previous; in `restored` it leaves that file alone. Then it confirms that its own policy is `always`, turns
    off the updater, and calls tidy(), which removes it.

    Locks: expects `lock`. Raises what run_step() raises, and NoRoom or another OSError if the journal can't be written
    outside the step; the caller calls it again, because nobody else could finish.
    """

    def clean() -> None:
        if op.state == State.KEPT:
            write_current(context.state, op.new, op.old, context.space)
        set_policy(context, context.container, "always")
        turn_off(context, op.updater.container, successor=None)
        tidy(context)

    run_step(context, op, "clean", clean)
    context.journal.set_state(op, State.DONE)


def _need_room(context: Context, size: int) -> None:
    """This much, and the reserve."""
    try:
        context.space.refuse_below(size if context.space.has_reserve() else size + limits.RESERVE)
        context.space.refill()
    except NoRoom as e:
        raise Final(str(e.strerror)) from e
