"""One replacement of the agent on the pretend machine, and what must be true at its end, whatever happened on the way.

A failure names its scenario. This plays it again and prints all that happened:

    .venv/bin/python -m tests.unit.replacing to=v2 engine=28 seed=3 kill@17 reboot@40
"""

import json
import secrets
import sys
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass, field, replace
from itertools import count
from typing import Any
from unittest.mock import patch

from deep.agent.request import request_upgrade
from deep.core.docker import INSTALL_LABEL
from deep.core.files import read_json
from deep.core.journal import Journal, Operation, Result, Side, State, side_to_json
from deep.core.lock import Lock, is_alive
from deep.core.space import Space
from deep.core.spec import AGENT, UPDATER, container_name, parse, to_docker
from tests.unit.machine import BROKEN, IMAGES, INSTALL, Fault, Machine

LONG = 6000.0  # seconds; more than any wait in the plan, several times over
QUIET = 20.0  # after the end, for whoever would still do something
V0, V1 = container_name("agent", "0000-00000000"), container_name("agent", "0001-00000001")
FOREIGN = ("recipes", "resting", "deep-agent-0009-ffffffff")  # the last is another installation's

NEW = {Result.UPGRADED}
OLD = {Result.ROLLED_BACK}
NOTHING = {Result.NOT_STARTED}


@dataclass(frozen=True)
class Scenario:
    to: str = "v2"  # an image of the machine, such as v2, crash or mute
    engine: str = "28"
    seed: int = 0
    faults: tuple[Fault, ...] = ()
    download: bool = False  # the image isn't there yet

    def __str__(self) -> str:
        options = ["download"] if self.download else []
        faults = [str(f) for f in self.faults]
        return " ".join([f"to={self.to}", f"engine={self.engine}", f"seed={self.seed}", *options, *faults])

    @staticmethod
    def parse(text: str) -> "Scenario":
        words = text.split()
        named = dict(w.split("=") for w in words if "=" in w)
        return Scenario(
            to=named.get("to", "v2"),
            engine=named.get("engine", "28"),
            seed=int(named.get("seed", "0")),
            faults=tuple(Fault.parse(w) for w in words if "@" in w),
            download="download" in words,
        )

    def with_faults(self, *faults: Fault) -> "Scenario":
        return replace(self, faults=self.faults + faults)


@dataclass
class Played:
    """What a test may want to know afterwards."""

    result: Result
    reason: str
    changes: list[str]
    requests: list[str]
    log: list[str]
    company: list[int]
    handed_over: int  # the number of changes when the updater became responsible, or 0
    starts: dict[str, int] = field(default_factory=dict)  # of the old and the new agent


def side(container: str, version: int) -> Side:
    image = IMAGES[f"deep:v{version}"]
    return Side(container, image.id, image.version, AGENT.to_json())


def install(machine: Machine) -> None:
    """Version 1 runs, version 0 is kept as the previous one, and others have containers too."""
    state, docker = machine.state, machine.docker()
    for folder in ("ops", "alive", "proofs", "logs"):
        (state / folder).mkdir()
    (state / "lock").touch()
    old, before = side(V1, 1), side(V0, 0)
    (state / "install.json").write_text(json.dumps({"format": 1, "install": INSTALL}))
    current = {"format": 1, "current": side_to_json(old), "previous": side_to_json(before)}
    (state / "current.json").write_text(json.dumps(current))
    space = Space(state)
    space.refill()
    updater = Side(container_name("updater", "0001-00000001"), before.image, before.version, UPDATER.to_json())
    done = Operation("0001-00000001", before, old, updater, state=State.DONE, result=Result.UPGRADED)
    Journal(state, space).create(done)
    for one, policy in ((before, "no"), (old, "always")):
        (state / "alive" / one.container).touch()
        docker.create(one.container, to_docker(parse(one.spec), one.container, one.image, one.version, policy))
    other = machine.docker("another-install")
    for name in FOREIGN:
        role = {"deep.role": "agent"} if name.startswith("deep") else {}
        body = {"Image": "deep:v1", "Cmd": ["agent"], "Labels": role}
        other.create(name, {**body, "HostConfig": {"RestartPolicy": {"Name": "always" if name != "resting" else "no"}}})
        if name != "resting":
            other.start(name)
    del machine.containers["recipes"].config["Labels"][INSTALL_LABEL]
    del machine.containers["resting"].config["Labels"][INSTALL_LABEL]
    machine.containers[V0].status = "exited"
    docker.start(V1)


def latest(machine: Machine) -> dict[str, Any]:
    """The newest operation, as it is on the disk."""
    return read_json(max((machine.state / "ops").glob("*.json")))


class Course:
    """Follows the operation, and reads it only when a file has changed."""

    def __init__(self, machine: Machine) -> None:
        self._machine, self._seen = machine, -1
        self.state = ""
        self.handed_over = 0

    def done(self) -> bool:
        if self._seen != self._machine.written:
            self._seen = self._machine.written
            self.state = str(latest(self._machine)["state"])
            if not self.handed_over and self.state in ("switching", "restoring", "kept"):
                self.handed_over = len(self._machine.changes)
        return self.state == "done"


def begin(machine: Machine, to: str) -> str:
    """Asks for the upgrade, as a user would, and counts from here. Returns the new agent's name."""
    version = IMAGES[f"deep:{to}"].version
    asking = machine.context("command")
    op = machine.command(lambda: request_upgrade(asking, f"deep:{to}", version))
    machine.counting = True
    return op.new.container


def play(scenario: Scenario, allowed: Collection[Result] = NEW, fail: bool = True) -> Played:
    """From the request to the end. Raises AssertionError if the end isn't all new or all old, and one of these results.

    NotImplementedError comes through as it is.
    """
    numbers = count(2)
    with (
        patch.object(secrets, "token_hex", lambda size=4: f"{next(numbers):0{size * 2}x}"),
        Machine(scenario.engine, scenario.seed, scenario.faults) as machine,
    ):
        install(machine)
        if scenario.download:
            image = f"deep:{scenario.to}"
            machine.engine.registry[image] = machine.engine.images.pop(image)
        machine.run(5)
        before = (machine.state / "current.json").read_bytes()
        starts = machine.containers[V1].starts
        new = begin(machine, scenario.to)
        course = Course(machine)
        ended = machine.run(LONG, lambda: course.done() or bool(machine.wrong))
        # A fault that comes last may only show later, such as a disk that is still full.
        machine.run(QUIET + max(0, machine.troubled_until - machine.timeline.now))
        op = latest(machine)
        problems = list(machine.wrong)
        if not ended:
            problems.append(f"after {LONG:g} seconds it is still {op['state']}")
        else:
            pruned = any(f.what in ("prune", "delete-old") for f in scenario.faults)
            problems += look(machine, op, before, new, pruned)
            if (new, "no") in machine.crashed:  # a fault ended it on trial, which nobody can tell from a bad version
                allowed = {*allowed, Result.ROLLED_BACK}
            if op["result"] not in allowed:
                problems.append(f"it ended as {op['result']} ({op['reason']}), not {' or '.join(allowed)}")
        if problems and fail:
            again = f".venv/bin/python -m tests.unit.replacing {scenario}"
            raise AssertionError("\n".join([f"{scenario}", *problems, "", machine.tail(), "", f"Again: {again}"]))
        return Played(
            result=Result(op["result"]) if op["result"] else Result.NOT_STARTED,
            reason=op["reason"] or "",
            changes=machine.changes,
            requests=machine.requests,
            log=machine.log,
            company=machine.company,
            handed_over=course.handed_over,
            starts={
                "old": machine.containers[V1].starts - starts if V1 in machine.containers else -1,
                "new": machine.containers[new].starts if new in machine.containers else 0,
            },
        )


def look(machine: Machine, op: dict[str, Any], before: bytes, new: str, pruned: bool = False) -> list[str]:
    """What is wrong at the end: it has to be all new or all old, with nothing left over and nothing else touched.

    The previous agent may be missing if someone has pruned it.
    """
    problems = []
    upgraded = op["result"] == "upgraded"
    winner, previous, gone = (new, V1, V0) if upgraded else (V1, V0, new)
    ours = {
        name: f"{c.status} {c.policy}"
        for name, c in machine.containers.items()
        if c.labels.get(INSTALL_LABEL) == INSTALL
    }
    wanted = {winner: "running always", previous: "exited no"}
    if pruned and previous not in ours:
        del wanted[previous]
    if ours != wanted:
        problems.append(f"the containers are {ours}, not {wanted}; {gone} should be gone")
    alive = {name for name in ours if is_alive(machine.state, name)}
    if alive != {winner}:
        problems.append(f"alive are {sorted(alive)}, not only {winner}")
    current = (machine.state / "current.json").read_bytes()
    if upgraded:
        data = json.loads(current)
        sides = [data["current"]["container"], data["current"]["image"], data["previous"]["container"]]
        if sides != [new, machine.containers[new].image.id if new in machine.containers else None, V1]:
            problems.append(f"current.json is about {sides}")
        if data["current"]["version"] != op["new"]["version"]:
            problems.append(f"current.json has version {data['current']['version']}")
    elif current != before:
        problems.append("current.json was changed, although nothing was upgraded")
    lock = Lock(machine.state / "lock")
    if not machine.run(200, lambda: not lock.held()):  # it may be waiting for Docker's answer
        problems.append("somebody still holds the lock")
    if not Space(machine.state).has_reserve() and not machine.disk.used:
        machine.run(120)
        if not Space(machine.state).has_reserve():
            problems.append("there is room, but the reserve isn't taken back")
    problems += foreign(machine)
    return problems


def foreign(machine: Machine) -> list[str]:
    found = {name: machine.containers.get(name) for name in FOREIGN}
    seen = {name: f"{c.status} {c.policy}" if c else "gone" for name, c in found.items()}
    wanted = {name: "created no" if name == "resting" else "running always" for name in FOREIGN}
    return [] if seen == wanted else [f"others' containers are {seen}"]


if __name__ == "__main__":
    scenario = Scenario.parse(" ".join(sys.argv[1:]))
    if scenario.to not in BROKEN and f"deep:{scenario.to}" not in IMAGES:
        sys.exit(__doc__)
    played = None
    with suppress(BrokenPipeError):
        played = play(scenario, set(Result), fail=False)
        print("\n".join(played.log))
        print(f"\n{scenario}: {played.result} {played.reason}, {len(played.changes)} changes")
        play(scenario, set(Result))
