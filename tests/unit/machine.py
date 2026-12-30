"""A pretend machine on which the real agent and updater run, one at a time and with a pretend clock.

Each program is a thread that only runs while all others wait. It gives way when it sleeps, and with a seed also before
some of its requests to Docker. So the same faults and the same seed give the same run, always.

Every change is counted: each request that changes something in Docker, and each file that is made, replaced or deleted
in the state folder, whichever code does it. A fault happens right after a change, or instead of an answer:

    kill@17       who made change 17 crashes
    others@17     all others of ours crash
    reboot@17     the machine loses its power
    full@17       another program fills the disk; there is room again later
    fuller@17     the same, and it also takes what the reserve releases
    socket@17     Docker restarts with live-restore: all go on, with a dead socket
    down@17       the same, but Docker is away for 5 minutes
    hide-new@17   a reboot after which Docker doesn't know this container (old, new or updater), until Docker restarts
    lie-new@17    the same, but Docker says that it runs
    prune@17      someone removes all stopped containers of ours
    delete-new@17  someone removes this container, although it runs
    lose@9        request 9 is carried out, but nothing answers until the time is up
    cut@9         request 9 is carried out, and the connection breaks
    fail@9        request 9 fails, for no lasting reason
"""

import errno
import os
import sys
import tempfile
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from unittest.mock import patch

from deep.agent import main as agent
from deep.agent.probe import probe
from deep.core import limits
from deep.core.clock import Clock
from deep.core.docker import INSTALL_LABEL, Docker, DockerTimeout, DockerUnreachable, Json
from deep.core.journal import Journal
from deep.core.lock import Lock, alive_lock
from deep.core.space import Space, Watch
from deep.core.steps import Context
from deep.rehearsal.main import rehearse
from deep.updater import main as updater
from tests.unit.engine import Container, Disk, Engine, Image, Programs, SimDocker, Timeline

INSTALL = "test-install"
ROOM_AFTER = 150.0  # seconds until a full disk has room again
STEPS = 60_000  # after so many it is going round in circles
ON_REQUESTS = ("lose", "cut", "fail")
BROKEN = {
    "no-start": "there is no such program in the image",
    "no-probe": "the probe says no",
    "crash": "the agent ends at once",
    "hang": "the agent does nothing, and doesn't even end when it is asked to",
    "mute": "the agent is alive, but proves nothing",
    "cannot-upgrade": "the agent works, but its image can't run as its child",
    "broken-updater": "the agent works, but the updater of this version doesn't",
    "dies-late": "the agent proves itself and ends 5 seconds later",
}
WORKS_ONCE = "works-once"  # the agent is good, but when it starts again it is alive and proves nothing
IMAGES = {
    **{f"deep:v{n}": Image(f"sha256:v{n}", version=f"{n}.0.0") for n in range(5)},
    **{f"deep:{kind}": Image(f"sha256:{kind}", kind=kind, version="2.0.0") for kind in (*BROKEN, WORKS_ONCE)},
}


class Killed(BaseException):
    """The program is dead. Not an Exception, so that the code under test doesn't handle it."""


@dataclass(frozen=True)
class Fault:
    what: str
    at: int

    def __str__(self) -> str:
        return f"{self.what}@{self.at}"

    @staticmethod
    def parse(text: str) -> "Fault":
        what, at = text.split("@")
        return Fault(what, int(at))


@dataclass
class Process:
    name: str
    container: Container | None  # none for a command that a test runs
    socket: int
    program: Callable[[], int]
    go: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(0))
    back: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(0))
    waits: int = 0  # so that an old alarm wakes nobody
    error: BaseException | None = None  # raised where it waits
    dead: bool = False  # nothing it still does may have an effect
    finished: bool = False
    locks: list[Lock] = field(default_factory=list)
    doom: list[Fault] = field(default_factory=list)  # what happens as soon as its last change is complete
    failure: BaseException | None = None


class SimClock(Clock):
    def __init__(self, machine: "Machine") -> None:
        self._machine = machine

    def now(self) -> float:
        return self._machine.timeline.now

    def sleep(self, seconds: float) -> None:
        self._machine.sleep(seconds)


_here = threading.local()
_machine: "Machine | None" = None


def _audit(event: str, args: tuple[Any, ...]) -> None:
    """Python calls this before it opens, renames or deletes a file, so no code can change one unseen."""
    if _machine is None or event not in ("open", "os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.truncate"):
        return
    if isinstance(args[0], int) or args[0] is None:
        return
    path = os.fsdecode(args[0])
    if event in ("os.remove", "os.rmdir") and args[1] >= 0:  # inside a folder that is open, as shutil.rmtree() does it
        path = os.path.join(_machine.state, "folder", path)
    if path.startswith(_machine.root):
        _machine.touched(event, path, args)


_audit_added = False


class Machine(Programs):
    def __init__(
        self,
        engine: str = "28",
        seed: int = 0,
        faults: tuple[Fault, ...] = (),
        idle: bool = False,
        thorough: bool = False,
    ) -> None:
        """If it is idle, agents and updaters only hold their alive lock, for tests of a single part.

        Only if it is thorough, a new version also rehearses a whole replacement. That takes as long as the upgrade
        itself, and test_rehearsal.py is about it.
        """
        super().__init__(Timeline(seed))
        self.idle, self.thorough = idle, thorough
        self.installs = {INSTALL}  # whose containers have Deep's programs
        self.version, self.faults = engine, faults
        self.clock = SimClock(self)
        self.processes: dict[str, Process] = {}  # by container
        self._all: list[Process] = []
        self.broken: set[str] = set()  # images whose programs can't be started any more
        self.log: list[str] = []
        self.wrong: list[str] = []  # what must never be, at any moment
        self.changes: list[str] = []
        self.requests: list[str] = []
        self.company: list[int] = []  # how many agents and updaters were running at each change
        self.crashed: list[tuple[str, str]] = []  # by a fault: which container, and its policy then
        self.counting = False
        self.counting_commands = False
        self.troubled_until = 0.0  # when the last fault ends that ends by itself
        self.written = 0  # goes up with every file that changes
        self._steps = 0

    def __enter__(self) -> Self:
        global _machine, _audit_added
        assert _machine is None, "one machine at a time"
        self._folder = tempfile.TemporaryDirectory(prefix="deep-machine-")
        self.root = self._folder.name
        self.state = Path(self.root) / "state"
        self.state.mkdir()
        self.disk = Disk(self.state)
        self.engine = Engine(self.version, self.timeline, self.disk, self)
        self.engine.images = {name: image for name, image in IMAGES.items()}
        self._patches: list[Any] = [
            patch.object(Docker, "_request", SimDocker._request),
            patch.object(Docker, "_ask", self.ask, create=True),
            patch.object(Lock, "acquire", self._acquire(Lock.acquire)),
            patch("os.statvfs", self._statvfs),
            patch("os.fsync", lambda file: None),
        ]
        if not self.thorough:
            self._patches.append(patch("deep.rehearsal.main._replace", lambda kind: 0))
        for change in self._patches:
            change.start()
        if not _audit_added:
            sys.addaudithook(_audit)
            _audit_added = True
        _machine = self
        return self

    def __exit__(self, kind: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None) -> None:
        global _machine
        for process in self._all:
            self._kill(process)
        _machine = None
        for change in reversed(self._patches):
            change.stop()
        self._folder.cleanup()

    # For tests.

    @property
    def containers(self) -> dict[str, Container]:
        return self.engine.containers

    def docker(self, install: str = INSTALL) -> Docker:
        return Docker("simulated", install)

    def context(self, container: str) -> Context:
        space = Space(self.state)
        return Context(
            container=container,
            install=INSTALL,
            state=self.state,
            docker=self.docker(),
            journal=Journal(self.state, space),
            space=space,
            watch=Watch(space, self.clock),
            clock=self.clock,
        )

    def run(self, seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
        """Lets the machine go on. Raises NotImplementedError if one of the programs did."""
        return self.timeline.run(seconds, until)

    def command[T](self, action: Callable[[], T], seconds: float = 600) -> T:
        """Runs it as a program of its own, as `python -m deep` would, and returns what it returns.

        Raises what it raises, SystemExit too, and Killed if a fault ended it.
        """
        results: list[T] = []

        def program() -> int:
            results.append(action())
            return 0

        process = Process("command", None, self.engine.sockets, program)
        self._launch(process)
        assert self.run(seconds, lambda: process.finished), f"the command takes too long\n{self.tail()}"
        if process.failure:
            raise process.failure
        if not results:
            raise Killed
        return results[0]

    def tail(self, lines: int = 60) -> str:
        return "\n".join(self.log[-lines:])

    def note(self, text: str) -> None:
        self.log.append(f"{self.timeline.now - 1000:8.2f}  {text}")

    # The programs in the containers.

    def starts(self, container: Container) -> bool:
        return container.image.kind != "no-start" and container.image.id not in self.broken

    def deaf(self, container: Container) -> bool:
        return container.image.kind == "hang" and container.labels.get("deep.role") == "agent"

    def start(self, container: Container) -> None:
        self.note(f"{container.name} starts")
        program = self._program(container)
        if program:
            process = Process(container.name, container, self.engine.sockets, program)
            self.processes[container.name] = process
            self._launch(process)

    def end(self, container: Container, how: str) -> None:
        self.note(f"{container.name} gets a {how}")
        process = self.processes.get(container.name)
        if process and not process.finished:
            # Whoever is told to stop, ends right there: Deep's handler of SIGTERM calls sys.exit().
            self._kill(process, SystemExit(0) if how == "stop" else None)

    def wait(self, seconds: float) -> None:
        if self._current():
            self.sleep(seconds)
        else:
            self.run(seconds)

    def _program(self, container: Container) -> Callable[[], int] | None:
        name, kind, role = container.name, container.image.kind, container.labels.get("deep.role")
        if container.labels.get(INSTALL_LABEL) not in self.installs:
            return None  # not Deep's: it just runs
        if role in ("probe", "child"):
            if container.command[-1] == "rehearse":
                return lambda: 1 if kind in ("cannot-upgrade", "broken-updater") else rehearse(self.state, "simulated")
            says_no = kind == ("no-probe" if role == "probe" else "cannot-upgrade")
            return lambda: 1 if says_no else probe(self.state, "simulated")
        if role in ("agent", "updater") and self.idle and kind == "good":
            return lambda: self._idle(name)
        if role == "updater":
            return lambda: updater.run(self._watched(name))
        assert role == "agent", f"nobody knows what {name} should do"
        if kind == "crash":
            return lambda: 1
        if kind in ("hang", "mute") or (kind == WORKS_ONCE and container.starts > 1):
            return lambda: self._idle(None if kind == "hang" else name)
        if kind == "dies-late":
            self._end_after_its_proof(container)
        return lambda: agent.run(self._watched(name))

    def _watched(self, name: str) -> Context:
        """With the disk being looked at, as the thread does that Watch.start() makes."""
        context, process = self.context(name), self._current()
        assert process

        def look() -> None:
            if not process.finished:
                context.watch.look()
                self.timeline.after(limits.WATCH_EVERY, look)

        self.timeline.after(0, look)
        return context

    def _idle(self, holds: str | None) -> int:
        if holds:
            alive_lock(self.state, holds).acquire(5, self.clock)
        while True:
            self.clock.sleep(60)

    def _end_after_its_proof(self, container: Container) -> None:
        run, proof = container.run, self.state / "proofs" / f"{container.name}.json"

        def end() -> None:
            if container.run == run:
                self.engine.crash(container)

        def look() -> None:
            if container.run == run:
                if proof.exists():
                    self.timeline.after(5, end)
                else:
                    self.timeline.after(0.5, look)

        self.timeline.after(0.5, look)

    # Taking turns.

    def _launch(self, process: Process) -> None:
        def body() -> None:
            process.go.acquire()
            _here.process = process
            code = 1
            try:
                if process.error:
                    raise process.error
                code = process.program()
            except Killed:
                pass
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 0
                if not process.container:
                    process.failure = e
            except BaseException as e:
                process.failure = e
                self.note(f"{process.name} fails: {traceback.format_exc()}")
            process.finished = True
            for lock in process.locks:
                lock.release()  # as the kernel does
            if process.container and not process.dead:
                self.note(f"{process.name} ends with {code}")
                self.engine.ended(process.container, code)
            process.back.release()

        self._all.append(process)
        threading.Thread(target=body, name=process.name, daemon=True).start()
        self._wake_after(process, 0.2)

    def _wake_after(self, process: Process, seconds: float) -> None:
        process.waits += 1
        alarm = process.waits

        def wake() -> None:
            if process.waits == alarm and not process.finished:
                self._resume(process)
                if isinstance(process.failure, NotImplementedError):
                    raise process.failure

        self.timeline.after(seconds, wake)

    def _resume(self, process: Process) -> None:
        """Lets it run until it waits again or ends."""
        process.waits += 1
        process.go.release()
        process.back.acquire()

    def _kill(self, process: Process, error: BaseException | None = None) -> None:
        if process.finished or process.dead:
            return
        process.dead = True
        if process is not self._current():  # the current one finds out by itself
            process.error = error or Killed()
            self._resume(process)

    def _current(self) -> Process | None:
        return getattr(_here, "process", None)

    def sleep(self, seconds: float) -> None:
        process = self._current()
        assert process, "only programs sleep; a test calls run()"
        self._alive(process)
        self._wait(process, seconds)

    def _wait(self, process: Process, seconds: float) -> None:
        self._wake_after(process, seconds)
        process.back.release()
        process.go.acquire()
        if process.error:
            raise process.error

    def _alive(self, process: Process) -> None:
        """Before anything it does. Its doom comes first."""
        while process.doom and not process.dead:
            self._happens(process.doom.pop(0), process)
        self._steps += 1
        if self._steps == STEPS:
            self.wrong.append("it goes round in circles")
        if process.dead or self._steps >= STEPS:
            raise Killed

    def _give_way(self, process: Process) -> None:
        if self.timeline.random and self.timeline.random.random() < 0.2:
            self._wait(process, 0)

    # What the programs do.

    def ask(self, method: str, target: str, body: Json | None, timeout: float) -> tuple[int, Any]:
        """One request to Docker."""
        process = self._current()
        if process is None:
            return self.engine.request(method, target, body, timeout)
        self._alive(process)
        self._give_way(process)
        self.timeline.now += 0.01
        if process.socket != self.engine.sockets or not self.engine.up:
            raise DockerUnreachable("nobody listens on this socket")
        text = self._describe(method, target, body)
        faults = self._count(self.requests, process, text, [f for f in self.faults if f.what in ON_REQUESTS])
        if any(f.what == "fail" for f in faults):
            self.note(f"{process.name}: {text} fails")
            return 500, "cannot update a stopped container"
        if method != "GET":
            self._allowed(process, method, target, body)
        status, answer = self.engine.request(method, target, body, timeout)
        if method != "GET":
            self.note(f"{process.name}: {text}: {status}{f' {answer}' if status >= 400 else ''}")
            if status < 300:
                self._changed(process, text)
        self._alive(process)
        for fault in faults:
            if fault.what == "lose":
                self._wait(process, timeout)
                raise DockerTimeout("nothing came")
            raise DockerUnreachable("the connection broke")
        return status, answer

    def touched(self, event: str, path: str, args: tuple[Any, ...]) -> None:
        """A file is about to be changed, or only opened."""
        process, name = self._current(), os.path.relpath(path, self.state)
        if process and process.dead:
            raise Killed
        new = not os.path.lexists(path)
        if event == "open":
            flags = args[2]
            makes = bool(flags & os.O_CREAT) and new
            if not makes and not flags & (os.O_TRUNC | os.O_WRONLY | os.O_APPEND):
                return  # it reads, or opens a lock
            if process:
                self._alive(process)
            size = limits.RESERVE if name.startswith("reserve") else 4096
            if self.disk.full(size):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), path)
        elif new and event != "os.mkdir" and not name.startswith("folder"):
            return  # it isn't there
        self.written += 1
        if process:
            self._alive(process)
            text = f"{event.removeprefix('os.')} {name}"
            self.note(f"{process.name}: {text}")
            self._changed(process, text)

    def _describe(self, method: str, target: str, body: Json | None) -> str:
        path = target.split("?")[0].removeprefix("/v1.44/").removeprefix("/")
        for container in self.containers.values():
            path = path.replace(container.id, container.name)
        if path == "containers/create":
            path += " " + target.split("name=")[1]
        if path.endswith("/update"):
            path += " " + (body or {})["RestartPolicy"]["Name"]
        return f"{method} {path}"

    def _count(self, seen: list[str], process: Process, text: str, faults: list[Fault]) -> list[Fault]:
        """The faults that belong to this one. Only agents and updaters count, once a test has asked for it: a probe
        that is disturbed may just say no."""
        if not self.counting or not self._counts(process):
            return []
        seen.append(f"{process.name}: {text}")
        return [f for f in faults if f.at == len(seen)]

    def _counts(self, process: Process) -> bool:
        if process.container is None:
            return self.counting_commands
        return process.container.labels["deep.role"] in ("agent", "updater")

    def _crash(self, container: Container) -> None:
        self.crashed.append((container.name, container.policy))
        self.engine.crash(container)

    def _changed(self, process: Process, text: str) -> None:
        faults = [f for f in self.faults if f.what not in ON_REQUESTS]
        before = len(self.changes)
        process.doom += self._count(self.changes, process, text, faults)
        if len(self.changes) > before:
            self.company.append(sum(1 for p in self.processes.values() if not p.finished and self._counts(p)))

    def _happens(self, fault: Fault, process: Process) -> None:
        self.note(f"--- {fault}, after {self.changes[fault.at - 1]}")
        kind, _, whom = fault.what.partition("-")
        if kind in ("full", "fuller", "hide", "lie"):
            self.troubled_until = self.timeline.now + ROOM_AFTER
        match kind:
            case "kill":
                if process.container:
                    self._crash(process.container)
                else:
                    self._kill(process)
            case "others":
                for name, other in list(self.processes.items()):
                    if other is not process and not other.finished and self._counts(other):
                        self._crash(self.containers[name])
            case "reboot":
                self.engine.reboot()
            case "full" | "fuller":
                self.disk.fill()
                self.disk.greedy = kind == "fuller"
                self.timeline.after(ROOM_AFTER, self._room)
            case "socket" | "down":
                self.engine.restart(live_restore=True, seconds=3 if kind == "socket" else 300)
            case "hide" | "lie":
                affected = [c for c in self.containers.values() if self._part(c) == whom]
                self.engine.reboot()
                for container in affected:
                    container.lies = "hidden" if kind == "hide" else "running"
                self.timeline.after(ROOM_AFTER, self.engine.reboot)
            case "prune" | "delete":
                for container in list(self.containers.values()):
                    ours = container.labels.get(INSTALL_LABEL) == INSTALL
                    if ours and (not container.on if kind == "prune" else self._part(container) == whom):
                        self.note(f"someone removes {container.name}")
                        self.engine.delete(container)
            case _:
                raise AssertionError(f"unknown fault {fault}")

    def _room(self) -> None:
        self.note("there is room again")
        self.disk.empty()

    def _part(self, container: Container) -> str:
        """old, new or updater, in the latest operation."""
        op = Journal(self.state, Space(self.state)).open_operation()
        sides = {"old": op.old, "new": op.new, "updater": op.updater} if op else {}
        return next((part for part, side in sides.items() if side.container == container.name), "")

    def _allowed(self, process: Process, method: str, target: str, body: Json | None) -> None:
        """No way back, no step: whoever is turned off, someone else has to run who comes back by himself."""
        parts = target.split("?")[0].split("/")
        container = self.engine.find(parts[3]) if len(parts) > 3 else None
        if not container or container.labels.get("deep.role") not in ("agent", "updater") or not container.on:
            return
        turns_off = parts[-1] == "update" and body == {"RestartPolicy": {"Name": "no"}}
        if not (turns_off or parts[-1] == "stop"):
            return
        others = [
            c.name
            for c in self.containers.values()
            if c is not container and c.on and c.policy == "always" and c.labels.get(INSTALL_LABEL) == INSTALL
            and c.labels.get("deep.role") in ("agent", "updater")
        ]  # fmt: skip
        if not others:
            self.wrong.append(f"{process.name} turned off {container.name}, and nobody else has `always`")
        if parts[-1] == "stop":
            if container.policy != "no":
                self.wrong.append(f"{container.name} was stopped while its policy was {container.policy}")
            if container.labels["deep.role"] == "agent" and self.disk.full():
                self.wrong.append(f"{container.name} was stopped on a full disk, where nothing can replace it")

    def _statvfs(self, path: object) -> os.statvfs_result:
        block = 4096
        free = self.disk.free() // block
        return os.statvfs_result((block, block, self.disk.size // block, free, free, 0, 0, 0, 0, 255))

    def _acquire(self, real: Callable[[Lock, float, Clock], bool]) -> Callable[[Lock, float, Clock], bool]:
        def acquire(lock: Lock, wait: float, clock: Clock) -> bool:
            got, process = real(lock, wait, clock), self._current()
            if got and process and lock not in process.locks:
                process.locks.append(lock)
            return got

        return acquire
