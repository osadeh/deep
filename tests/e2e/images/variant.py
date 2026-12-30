"""Runs Deep as `python -m deep` would, but impatiently, and broken in the way that VARIANT says.

A test controls it with files in the state folder:

    limits.json   other values for deep.core.limits
    ends-late     how many seconds the updater goes on after it was told to stop, as on a busy machine
    fault.json    {"point": POINT, "do": "exit" or "wait"}: what the first process that gets there has to do

A process that reaches the point replaces fault.json with fired.json, which says what was true at that moment. Then it
ends at once with exit code 99, or waits until the file `hold` is deleted. So a fault happens once, and never unseen.

    STEP:before   not even the journal knows that the step begins
    STEP:N        it is journaled as begun, and has changed N things in Docker so far
    STEP:after    it has done everything, but that isn't journaled yet
    STATE         the operation has just got this state
    rehearsal:before, rehearsal:after   the new agent on trial, before it checks itself and with its proof written

What the new agent's child rehearses, in a state folder of its own, reaches none of these.
"""

import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.client import HTTPResponse
from importlib import import_module
from pathlib import Path
from typing import Any

sys.path.insert(0, "/app")

from deep import __main__ as deep
from deep.core import limits
from deep.core.clock import Deadline
from deep.core.docker import Docker, Json
from deep.core.journal import Journal, Operation, State
from deep.core.steps import Context

VARIANT = os.environ.get("VARIANT", "good")

# As modules of any type, because their functions are replaced here.
agent: Any = import_module("deep.agent.main")
upgrade: Any = import_module("deep.agent.upgrade")
updater: Any = None if VARIANT == "broken-updater" else import_module("deep.updater.main")

STATE = Path("/var/lib/deep")
ME = os.environ.get("DEEP_CONTAINER", "")
KILLED = 99
SHORTER = {
    "LOOK_EVERY": 0.1,
    "RETRY_AFTER": 0.2,
    "RESTORE_AFTER": (0.2, 0.2, 0.2, 0.2),
    "BUSY_AFTER": 0.2,
    "PAUSE_CHECK_EVERY": 0.2,
    "PAUSE_LONGEST": 4.0,
    "UNEXPECTED_AFTER": 0.5,
    "PROVE_WITHIN": 40.0,
    "PROVE_STEADY": 1.5,
    "REVIVE_EVERY": 2.0,
    "WATCH_EVERY": 0.3,
    "REFILL_AFTER": 2.0,
    "STOP_WITHIN": 3,
}

type RunStep = Callable[[Context, Operation, str, Callable[[], None], Deadline | None], None]

changes: list[str] = []  # in Docker, by the present step
present = ""  # the step
asked_about = ""  # the container that Docker was asked about last


def shorten() -> None:
    try:
        others = json.loads((STATE / "limits.json").read_text())
    except FileNotFoundError:
        others = {}
    for name, value in {**SHORTER, **others}.items():
        assert hasattr(limits, name), f"there is no limit {name}"
        setattr(limits, name, value)


def reached(point: str) -> None:
    try:
        fault = json.loads((STATE / "fault.json").read_text())
    except FileNotFoundError:
        return
    if fault["point"] != point:
        return
    journal = json.loads(max((STATE / "ops").glob("*.json")).read_text())
    seen = {"point": point, "container": ME, "changes": changes, "state": journal["state"], "steps": journal["steps"]}
    if fault["do"] == "wait":
        (STATE / "hold").touch()
    with open(STATE / "fired.new", "w") as file:
        json.dump(seen, file)
        file.flush()
        os.fsync(file.fileno())
    (STATE / "fired.new").rename(STATE / "fired.json")
    (STATE / "fault.json").unlink()
    if fault["do"] == "exit":
        os._exit(KILLED)
    while (STATE / "hold").exists():
        time.sleep(0.05)


def watch_steps(run_step: RunStep) -> Any:
    def watched(
        context: Context, op: Operation, name: str, action: Callable[[], None], deadline: Deadline | None = None
    ) -> None:
        if context.state != STATE:
            run_step(context, op, name, action, deadline)
            return

        def act() -> None:
            global present
            present = name
            changes.clear()
            try:
                reached(f"{name}:0")
                action()
                reached(f"{name}:after")
            finally:
                present = ""

        reached(f"{name}:before")
        run_step(context, op, name, act, deadline)

    return watched


def watch_docker() -> None:
    real = Docker._request

    @contextmanager
    def request(
        self: Docker, method: str, path: str, body: Json | None = None, timeout: float | None = None
    ) -> Iterator[HTTPResponse]:
        global asked_about
        if method == "GET" and path.endswith("/json"):
            asked_about = path.split("/")[-2]
        with real(self, method, path, body, timeout) as response:
            yield response
        if present and method != "GET" and response.status < 300:
            what = path.split("?")[0].rsplit("/", 1)[-1]
            if method == "DELETE":  # it has an ID, which Deep has just asked for by name
                what = f"remove {asked_about.split('-')[1]}"
            changes.append(f"{what} {body['RestartPolicy']['Name']}" if what == "update" and body else what)
            reached(f"{present}:{len(changes)}")

    Docker._request = request  # type: ignore[method-assign]


def watch_states() -> None:
    real = Journal.set_state

    def set_state(self: Journal, op: Operation, state: State, reason: str | None = None) -> None:
        real(self, op, state, reason)
        if self._folder == STATE / "ops":  # and not the new agent's rehearsal
            reached(state)

    Journal.set_state = set_state  # type: ignore[method-assign]


def watch_rehearsal() -> None:
    real = agent.prove

    def prove(context: Context, op: Operation) -> None:
        on_trial = context.state == STATE and context.container == op.new.container
        if on_trial:
            reached("rehearsal:before")
        real(context, op)
        if on_trial:
            reached("rehearsal:after")

    agent.prove = prove


def break_function(module: Any, name: str) -> None:
    def fails(*_: object) -> None:
        raise RuntimeError(f"{name} is broken in this version")

    setattr(module, name, fails)


def end_late() -> None:
    try:
        seconds = float((STATE / "ends-late").read_text())
    except FileNotFoundError:
        return
    set_handler = signal.signal

    def set_late(number: int, handler: Any) -> Any:
        return set_handler(number, lambda *_: threading.Timer(seconds, os._exit, [0]).start())

    signal.signal = set_late  # type: ignore[assignment]


def die_late() -> None:
    """After its proof, but before the updater has watched it for long enough."""
    while not (STATE / "proofs" / f"{ME}.json").exists():
        time.sleep(0.05)
    time.sleep(limits.PROVE_STEADY / 2)
    print("dying late", flush=True)
    os._exit(1)


def main(args: list[str]) -> int:
    shorten()
    watch_docker()
    watch_states()
    watch_rehearsal()
    upgrade.run_step = watch_steps(upgrade.run_step)
    if updater:
        updater.run_step = watch_steps(updater.run_step)
    else:
        sys.modules["deep.updater.main"] = None  # type: ignore[assignment]  # whoever imports it gets an ImportError
    if VARIANT == "broken-restore":
        break_function(updater, "restore")
    if VARIANT == "broken-finish":
        break_function(agent, "finish")
    if args == ["updater"]:
        end_late()
    if VARIANT == "cannot-upgrade" and ME.startswith("deep-child-"):
        print("this version can't start a container")
        return 1
    if args == ["agent"]:
        if VARIANT == "crash":
            print("crashing")
            return 1
        while VARIANT == "hang":  # as a first process it ignores SIGTERM
            time.sleep(60)
        if VARIANT == "dies-late":
            threading.Thread(target=die_late, daemon=True).start()
    return deep.main(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
