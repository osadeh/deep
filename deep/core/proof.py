"""An agent or updater proves that it works by writing proofs/<container>.json: {"format": 1, "container": NAME}.

The file says nothing about whether it still runs; that is what its alive lock is for.
"""

import json
from collections.abc import Callable
from pathlib import Path

from deep.core import limits
from deep.core.clock import Deadline
from deep.core.docker import DockerUnreachable
from deep.core.files import Damaged, read_json, write_atomic
from deep.core.lock import is_alive
from deep.core.space import Space
from deep.core.steps import Context


def write_proof(state: Path, container: str, space: Space) -> None:
    """Writes this container's proof.

    Locks: expects the container's own alive lock, not `lock`. Raises NoRoom or another OSError.
    """
    write_atomic(_path(state, container), json.dumps({"format": 1, "container": container}).encode(), space)


def read_proof(state: Path, container: str) -> bool:
    """Whether there is a proof; a damaged one counts as none, because its owner writes it again.

    Locks: none. Raises OSError, but not FileNotFoundError.
    """
    try:
        return read_json(_path(state, container)).get("container") == container
    except (FileNotFoundError, Damaged):
        return False


def clear_proof(state: Path, container: str) -> None:
    """Deletes the proof, so that an old one can't count. Without one it does nothing.

    Before the container is started, expecting `lock` and its alive lock to be free; and by the container itself when it
    starts, expecting its own alive lock. Raises OSError.
    """
    _path(state, container).unlink(missing_ok=True)


def wait_for_proof(
    context: Context, container: str, deadline: Deadline, steady: float, absent: Callable[[bool], None]
) -> None:
    """Returns once the container is alive with a proof, and has been so for `steady` seconds.

    At every look at which it isn't alive, it calls absent() with whether it was alive earlier. Raises what that raises,
    TimeoutError (an OSError) after the deadline, and in both cases where a missing proof says nothing: NoRoom while
    there is no room to start a container, and DockerUnreachable while Docker is silent. run_step() makes them a pause.
    Locks: expects `lock`.
    """
    clock = context.clock
    since: float | None = None
    seen = False
    while True:
        context.space.need(limits.START_ROOM)
        alive = is_alive(context.state, container)
        if alive and read_proof(context.state, container):
            since = clock.now() if since is None else since
            if clock.now() - since >= steady:
                return
        else:
            since = None
            if not context.docker.answers(limits.ANSWER_WITHIN):
                raise DockerUnreachable(f"Docker doesn't answer while {container} has to prove itself")
            if not alive:
                absent(seen)
            if deadline.passed():
                raise TimeoutError(f"{container} didn't prove in time that it works")
        seen = seen or alive
        clock.sleep(limits.LOOK_EVERY)


def _path(state: Path, container: str) -> Path:
    return state / "proofs" / f"{container}.json"
