"""Imitates Docker itself, below Deep's client: SimDocker replaces only Docker._request(), so the client's code runs.

It does what tests/docker_contract.py found out about real Docker, a full disk included. Two things are only known from
slice 1a and not in the contract: containers that Docker 29 hides after a reboot with almost no space, and a policy
change that fails because the container is just ending.
"""

import heapq
import json
import random
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from deep.core import limits
from deep.core.docker import Docker, DockerError, DockerTimeout, DockerUnreachable, Json

NEEDS = 1 << 20  # with 1 MB Docker can still create and start; see test_e8_one_megabyte_is_enough
BOOT = 3.0  # seconds
VERSIONS = {
    "25": {"Version": "25.0.5", "ApiVersion": "1.44", "MinAPIVersion": "1.24"},
    "28": {"Version": "28.3.2", "ApiVersion": "1.51", "MinAPIVersion": "1.24"},
    "29": {"Version": "29.1.3", "ApiVersion": "1.52", "MinAPIVersion": "1.44"},
}


class Timeline:
    """The time, and all that is going to happen. A seed changes the order of what happens at the same moment."""

    def __init__(self, seed: int = 0) -> None:
        self.now = 1000.0
        self.random = random.Random(seed) if seed else None
        self._events: list[tuple[float, float, int, Callable[[], None]]] = []
        self._count = 0

    def after(self, seconds: float, action: Callable[[], None]) -> None:
        self._count += 1
        order = self.random.random() if self.random else 0.0
        heapq.heappush(self._events, (self.now + seconds, order, self._count, action))

    def run(self, seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
        """Goes on until the condition is true or the time is up, and says which."""
        end = self.now + seconds
        while not until():
            if not self._events or self._events[0][0] > end:
                self.now = max(self.now, end)
                return until()
            time, _, _, action = heapq.heappop(self._events)
            self.now = max(self.now, time)
            action()
        return True


class Disk:
    """Docker's disk, which also has the state folder with the reserve."""

    def __init__(self, state: Path | None = None, size: int = 20 << 30) -> None:
        self.size = size
        self.used = 0  # by other programs and images
        self.greedy = False  # whether they take what is released, too
        self._reserve = state / "reserve" if state else None

    def free(self) -> int:
        if self.greedy:
            return 0
        reserve = self._reserve.stat().st_size if self._reserve and self._reserve.exists() else 0
        return max(0, self.size - self.used - reserve)

    def full(self, needs: int = NEEDS) -> bool:
        return self.free() < needs

    def fill(self, leave: int = 0) -> None:
        self.used += self.free() - leave

    def empty(self) -> None:
        self.used, self.greedy = 0, False


@dataclass(frozen=True)
class Image:
    id: str
    size: int = 200 << 20
    kind: str = "good"  # what its programs do; for the machine
    version: str = "0"

    def described(self) -> Json:
        env = [f"DEEP_VERSION={self.version}"]
        config = {"Entrypoint": ["python", "-m", "deep"], "Cmd": None, "Env": env, "Labels": None}
        return {"Id": self.id, "Config": config}


@dataclass
class Container:
    id: str
    name: str
    image: Image
    command: tuple[str, ...]  # with the entrypoint
    config: Json
    host: Json
    policy: str
    status: str = "created"
    exit_code: int = 0
    restarts: int = 0
    starts: int = 0
    waits: float = 0.1  # before the next restart
    run: int = 0  # changes with every start and every end, so that late events know that they are late
    lies: str = ""  # "hidden", or "running" for one that Docker wrongly takes for running
    since: float = 0.0
    log: list[str] = field(default_factory=list)

    @property
    def labels(self) -> dict[str, str]:
        return cast(dict[str, str], self.config.get("Labels") or {})

    @property
    def on(self) -> bool:
        return self.status in ("running", "restarting")

    def seen(self) -> str:
        return "running" if self.lies == "running" else self.status

    def described(self) -> Json:
        status = self.seen()
        return {
            "Id": self.id,
            "Name": f"/{self.name}",
            "Image": self.image.id,
            "RestartCount": self.restarts,
            "State": {
                "Status": status,
                "Running": status in ("running", "restarting"),
                "Restarting": status == "restarting",
                "ExitCode": self.exit_code,
                "Pid": 0 if status != "running" else 4242,
                "Error": "",
            },
            "Config": {**self.config, "Labels": self.labels},
            "HostConfig": {**self.host, "RestartPolicy": {"Name": self.policy, "MaximumRetryCount": 0}},
        }


class Programs:
    """What runs in the containers. These are the ones of the contract; the machine has Deep's."""

    def __init__(self, timeline: Timeline) -> None:
        self.timeline = timeline
        self.engine: Engine

    def starts(self, container: Container) -> bool:
        """Whether there is such a program."""
        return container.command[0] != "/missing"

    def start(self, container: Container) -> None:
        if container.command[0] in ("true", "false"):
            code, run = int(container.command[0] == "false"), container.run

            def end() -> None:
                if container.run == run:
                    self.engine.ended(container, code)

            self.timeline.after(0.05, end)

    def end(self, container: Container, how: str) -> None:
        """Ends it at once. `how` is "stop" or "kill"."""

    def deaf(self, container: Container) -> bool:
        """Whether it ignores SIGTERM."""
        return container.command[0] == "sleep"

    def wait(self, seconds: float) -> None:
        """Lets time pass for whoever is talking to Docker."""
        self.timeline.run(seconds)


class Engine:
    def __init__(self, version: str, timeline: Timeline, disk: Disk, programs: Programs) -> None:
        self.version = version
        self.timeline, self.disk, self.programs = timeline, disk, programs
        programs.engine = self
        self.up = True
        self.sockets = 0  # which socket it listens on; every start of Docker makes a new one
        self.boots = 0
        self.containers: dict[str, Container] = {}
        self.images: dict[str, Image] = {}
        self.registry: dict[str, Image] = {}
        self.online = True
        self._made = 0

    # What a client can ask.

    def request(self, method: str, target: str, body: Json | None, timeout: float) -> tuple[int, Any]:
        """Status and answer. Raises DockerUnreachable."""
        if not self.up:
            raise DockerUnreachable("Docker is down")
        url = urlsplit(target)
        path = re.sub(r"^/v[\d.]+", "", url.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if path == "/version":
            return 200, VERSIONS[self.version]
        if path == "/containers/json":
            return 200, self._list(query)
        if path == "/containers/create":
            return self._create(query["name"], body or {})
        if path == "/images/create":
            return self._pull(query["fromImage"])
        if m := re.fullmatch(r"/images/(.+)/json", path):
            image = self.image(m[1])
            return (200, image.described()) if image else (404, f"No such image: {m[1]}")
        m = re.fullmatch(r"/containers/([^/]+)(?:/(json|start|stop|update|logs))?", path)
        assert m, f"the simulator doesn't know {method} {path}"
        container = self.find(m[1])
        if container is None or container.lies == "hidden":
            return 404, f"No such container: {m[1]}"
        match method, m[2]:
            case "GET", "json":
                return 200, container.described()
            case "GET", "logs":
                return 200, "\n".join(container.log).encode()
            case "POST", "start":
                return self._start(container)
            case "POST", "stop":
                return self._stop(container, int(query["t"]), timeout)
            case "POST", "update":
                if self.disk.full():
                    return self._no_space()
                container.policy = (body or {})["RestartPolicy"]["Name"]
                return 200, {"Warnings": None}
            case "DELETE", None:
                if container.seen() in ("running", "restarting"):
                    return 409, f"cannot remove container {container.name}: container is running"
                del self.containers[container.name]
                return 204, b""
        raise AssertionError(f"the simulator doesn't know {method} {path}")

    def find(self, name: str) -> Container | None:
        return self.containers.get(name) or next((c for c in self.containers.values() if c.id == name), None)

    def image(self, ref: str) -> Image | None:
        return self.images.get(ref) or next((i for i in self.images.values() if i.id == ref), None)

    def _list(self, query: dict[str, str]) -> list[Json]:
        wanted = set(json.loads(query.get("filters", "{}")).get("label", []))
        return [
            {"Id": c.id, "Names": [f"/{c.name}"], "State": c.seen(), "Labels": c.labels, "ImageID": c.image.id}
            for c in self.containers.values()
            if not c.lies and wanted <= {f"{k}={v}" for k, v in c.labels.items()}
        ]

    def _create(self, name: str, body: Json) -> tuple[int, Any]:
        image = self.image(body["Image"])
        if image is None:
            return 404, f"No such image: {body['Image']}"
        if name in self.containers:
            return 409, f'Conflict. The container name "/{name}" is already in use.'
        if self.disk.full():
            return self._no_space()
        self._made += 1
        defaults = image.described()["Config"]
        entrypoint = body.get("Entrypoint") or defaults["Entrypoint"]
        command = body.get("Cmd") or []
        host = dict(body.get("HostConfig") or {})
        policy = (host.pop("RestartPolicy", None) or {}).get("Name") or "no"
        config = {
            "Image": body["Image"],
            "Entrypoint": entrypoint,
            "Cmd": command or None,
            "Env": [*defaults["Env"], *(body.get("Env") or [])],
            "Labels": dict(body.get("Labels") or {}),
        }
        made = Container(f"{self._made:064x}", name, image, (*entrypoint, *command), config, host, policy)
        self.containers[name] = made
        return 201, {"Id": made.id, "Warnings": []}

    def _start(self, container: Container) -> tuple[int, Any]:
        if container.seen() == "running":
            return 304, b""
        if self.disk.full():
            return self._no_space()
        if not self.programs.starts(container):
            return 400, "failed to create task for container: exec: no such file or directory"
        container.restarts, container.waits = 0, 0.1
        self._run(container)
        return 204, b""

    def _stop(self, container: Container, seconds: int, timeout: float) -> tuple[int, Any]:
        if not container.on:
            if container.lies == "running":
                container.lies = ""
            return 304, b""
        run = container.run

        def stop() -> None:
            if container.run == run and container.on:
                self._end(container, "stop", 137 if self.programs.deaf(container) else 0)

        if container.status == "running" and self.programs.deaf(container) and seconds:
            self.timeline.after(seconds, stop)
            self.programs.wait(min(seconds, timeout))
            if timeout < seconds:
                raise DockerTimeout("no answer")
        stop()
        return 204, b""

    def _pull(self, ref: str) -> tuple[int, Any]:
        """A failure comes in a good answer, if Docker had begun to answer already."""
        if not self.online:
            return 500, "dial tcp: lookup registry: no such host"
        image = self.registry.get(ref)
        if image is None:
            return 404, f"manifest for {ref} not found"
        if ref not in self.images:
            if self.disk.full(image.size):
                self.disk.fill()  # it writes until nothing is left, and then tidies up
                self.programs.wait(limits.WATCH_EVERY * 2)
                self.disk.used -= min(self.disk.used, image.size // 2)
                return 200, json.dumps({"error": "write /var/lib/docker/tmp: no space left on device"}).encode()
            self.disk.used += image.size
            self.images[ref] = image
        return 200, b'{"status": "Pull complete"}\n{"status": "Downloaded"}\n'

    def _no_space(self) -> tuple[int, Any]:
        return 500, "mkdir /var/lib/docker/overlay2/x: no space left on device"

    # What happens to the machine.

    def crash(self, container: Container) -> None:
        """The program ends, not through Docker."""
        assert container.status == "running", f"{container.name} isn't running"
        run = container.run
        self.programs.end(container, "kill")
        if container.run == run:
            self.ended(container, 137)

    def delete(self, container: Container) -> None:
        """Someone does it by hand, with force."""
        if container.on:
            self._end(container, "kill", 137)
        del self.containers[container.name]

    def ended(self, container: Container, code: int) -> None:
        """The program ended by itself. Docker brings it back if its policy says so."""
        if container.status != "running":
            return
        if self.timeline.now - container.since > 10:
            container.waits = 0.1
        container.exit_code, container.status = code, "exited"
        container.run += 1
        if self.up and container.policy == "always":
            self._restart_soon(container)

    def power_off(self) -> None:
        """All ends at once, also what is asking for this."""
        self.up = False
        for container in self.containers.values():
            if container.on:
                container.status, container.exit_code = "exited", 255
                container.run += 1
                self.programs.end(container, "kill")

    def power_on(self) -> None:
        """Docker starts, or tries until there is room."""
        self.boots += 1
        boot = self.boots

        def start() -> None:
            if self.up or self.boots != boot:
                return
            if self.disk.full():
                self.timeline.after(1.0, start)
                return
            self.up = True
            self.sockets += 1
            for container in list(self.containers.values()):
                container.restarts, container.waits = 0, 0.1
                # Not one that was only created: that is the contract's answer on every engine.
                if container.policy == "always" and container.status == "exited" and not container.lies:
                    self._restart(container)

        self.timeline.after(BOOT, start)

    def reboot(self) -> None:
        self.power_off()
        for container in self.containers.values():
            container.lies = ""
        self.power_on()

    def restart(self, live_restore: bool, seconds: float = BOOT) -> None:
        """Only Docker. With live-restore the containers go on, but the socket that they have is dead."""
        if not live_restore:
            self.reboot()
            return
        self.up = False
        self.boots += 1

        def start() -> None:
            self.up = True
            self.sockets += 1
            for container in list(self.containers.values()):
                if container.policy == "always" and container.status in ("exited", "restarting"):
                    container.restarts, container.waits = 0, 0.1
                    self._restart(container)

        self.timeline.after(seconds, start)

    def _restart_soon(self, container: Container) -> None:
        container.status = "restarting"
        run = container.run

        def restart() -> None:
            if self.up and container.run == run and container.status == "restarting":
                self._restart(container)

        self.timeline.after(container.waits, restart)
        container.waits = min(60.0, container.waits * 2)

    def _restart(self, container: Container) -> None:
        container.restarts += 1
        if not self.programs.starts(container):
            container.status = "exited"
        elif self.version == "25" or not self.disk.full():
            self._run(container)
        else:
            container.status = "exited"  # it gives up, for good

    def _run(self, container: Container) -> None:
        container.status = "running"
        container.run += 1
        container.starts += 1
        container.since = self.timeline.now
        self.programs.start(container)

    def _end(self, container: Container, how: str, code: int) -> None:
        container.status, container.exit_code = "exited", code
        container.run += 1
        self.programs.end(container, how)


class Response:
    """What Docker._request() gives, as far as Docker's methods look at it."""

    chunked = True
    length = None

    def __init__(self, status: int, data: Any) -> None:
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self._data = data if isinstance(data, bytes) else json.dumps(data).encode()

    def read(self) -> bytes:
        return self._data


type Ask = Callable[[str, str, Json | None, float], tuple[int, Any]]


class SimDocker(Docker):
    def __init__(self, ask: Ask, install_id: str, timeout: float = 60.0) -> None:
        super().__init__("simulated", install_id, timeout)
        self._ask = ask

    @contextmanager
    def _request(self, method: str, path: str, body: Json | None = None, timeout: float | None = None) -> Iterator[Any]:
        data = None if body is None else json.loads(json.dumps(body))
        status, answer = self._ask(method, path, data, self._timeout if timeout is None else timeout)
        if status >= 400:
            raise DockerError(status, answer)
        yield Response(status, answer)
