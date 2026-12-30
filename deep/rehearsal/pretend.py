"""A small machine for the rehearsal: just enough Docker for one replacement, a clock that doesn't wait, and room."""

import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from email.message import Message
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from deep.core import limits
from deep.core.clock import Clock
from deep.core.docker import OLDEST_API, Docker, DockerError, Json
from deep.core.lock import Lock, alive_lock
from deep.core.space import Space

LONGEST = 3600.0
API = ".".join(str(number) for number in OLDEST_API)


class TooLong(Exception):
    """The rehearsal goes on and on. Not an error that run_step() would try again."""


class JumpingClock(Clock):
    """Sleeping only moves the time forward. It gives up after LONGEST, because some steps are tried without a limit."""

    def __init__(self) -> None:
        self._now = 0.0

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += seconds
        if self._now > LONGEST:
            raise TooLong(f"it isn't done after {LONGEST:g} pretend seconds")


class AmpleSpace(Space):
    """Always room, and never a real reserve: the folder may be in memory."""

    def available(self) -> int:
        return limits.REFILL_ABOVE * 1024

    def free(self) -> int:
        return self.available()

    def has_reserve(self) -> bool:
        return True

    def refill(self) -> None:
        pass


class Image(StrEnum):
    GOOD = "good"
    MUTE = "mute"  # its agent is alive, but never proves itself
    REFUSING = "refusing"  # its probe says no


class PretendDocker(Docker):
    """Answers as Docker does, for as much as a replacement needs. Any other request raises NotImplementedError.

    Only _request() is replaced, so the client's own code runs. A running agent or updater holds its alive lock. If
    its image is good, `started` is called with its name, to do what it does after its start. A probe or child is done
    at once.
    """

    def __init__(
        self, state: Path, install_id: str, images: Mapping[str, Image], started: Callable[[str], None]
    ) -> None:
        super().__init__("pretend", install_id)
        self._state = state
        self._images = images
        self._started = started
        self._containers: dict[str, Json] = {}  # by name, as inspect describes them
        self._alive: dict[str, Lock] = {}
        self._made = 0

    def close(self) -> None:
        """Releases the alive locks that are still held."""
        while self._alive:
            self._alive.popitem()[1].release()

    @contextmanager
    def _request(self, method: str, path: str, body: Json | None = None, timeout: float | None = None) -> Iterator[Any]:
        url = urlsplit(path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        data = json.dumps(self._answer(method, re.sub(r"^/v[\d.]+", "", url.path), query, body)).encode()
        yield SimpleNamespace(headers=Message(), read=lambda: data)

    def _answer(self, method: str, path: str, query: dict[str, str], body: Json | None) -> Any:
        match method, path:
            case "GET", "/version":
                return {"Version": "pretend", "ApiVersion": API, "MinAPIVersion": API}
            case "GET", "/containers/json":
                return self._list(query)
            case "POST", "/containers/create" if body:
                return self._create(query["name"], body)
        if method == "GET" and (m := re.fullmatch(r"/images/(.+)/json", path)):
            return {"Id": self._image_id(unquote(m[1]))}
        if m := re.fullmatch(r"/containers/([^/]+)(/\w+)?", path):
            match method, m[2]:
                case "GET", "/json":
                    return self._find(m[1])
                case "GET", "/logs":
                    return f"{self._find(m[1])['Name']} says nothing"
                case "POST", "/start":
                    return self._start(self._find(m[1]))
                case "POST", "/stop":
                    return self._stop(self._find(m[1]))
                case "POST", "/update" if body and set(body) == {"RestartPolicy"}:
                    return self._find(m[1])["HostConfig"].update(body)
                case "DELETE", None:
                    return self._delete(self._find(m[1]))
        raise NotImplementedError(f"the pretend Docker doesn't know {method} {path}")

    def _find(self, name: str) -> Json:
        """By name or ID."""
        for container in self._containers.values():
            if name in (container["Id"], _name(container)):
                return container
        raise DockerError(404, f"No such container: {name}")

    def _image_id(self, ref: str) -> str:
        """`ref` can be the ID too."""
        name = ref.removeprefix("sha256:")
        if name not in self._images:
            raise DockerError(404, f"No such image: {ref}")
        return f"sha256:{name}"

    def _list(self, query: dict[str, str]) -> list[Json]:
        wanted = set(json.loads(query["filters"])["label"])
        return [
            {"Id": c["Id"], "Names": [c["Name"]], "State": c["State"]["Status"], "Labels": c["Config"]["Labels"]}
            for c in self._containers.values()
            if (c["State"]["Running"] or query.get("all") == "1")
            and wanted <= {f"{key}={value}" for key, value in c["Config"]["Labels"].items()}
        ]

    def _create(self, name: str, body: Json) -> Json:
        image = self._image_id(body["Image"])
        if name in self._containers:
            raise DockerError(409, f'The container name "/{name}" is already in use.')
        self._made += 1
        config = json.loads(json.dumps(body))
        host = config.pop("HostConfig")
        self._containers[name] = {
            "Id": f"{self._made:064x}",
            "Name": f"/{name}",
            "Image": image,
            "State": {"Status": "created", "Running": False, "ExitCode": 0},
            "Config": {**config, "Labels": config.get("Labels") or {}},
            "HostConfig": host,
        }
        return {"Id": self._containers[name]["Id"]}

    def _start(self, container: Json) -> None:
        if container["State"]["Running"]:
            return
        name, role = _name(container), container["Config"]["Labels"].get("deep.role")
        image = self._images[container["Image"].removeprefix("sha256:")]
        if role in ("probe", "child"):
            container["State"].update(Status="exited", ExitCode=int(image == Image.REFUSING))
            return
        container["State"].update(Status="running", Running=True)
        if role in ("agent", "updater"):
            self._alive[name] = alive_lock(self._state, name)
            self._alive[name].acquire(0, Clock())
            if image == Image.GOOD:
                self._started(name)

    def _stop(self, container: Json) -> None:
        if not container["State"]["Running"]:
            return
        container["State"].update(Status="exited", Running=False)
        if alive := self._alive.pop(_name(container), None):
            alive.release()

    def _delete(self, container: Json) -> None:
        if container["State"]["Running"]:
            raise DockerError(409, f"cannot remove container {_name(container)}: container is running")
        del self._containers[_name(container)]


def _name(container: Json) -> str:
    return str(container["Name"]).removeprefix("/")
