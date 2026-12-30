"""The few Docker calls Deep needs, over the Unix socket.

Changing a container is refused unless its label says this installation created it. Calls are safe to repeat: already
started, already stopped and already gone are success.
"""

import json
import socket
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPResponse
from typing import Any
from urllib.parse import quote, urlencode

SOCKET = "/var/run/docker.sock"
INSTALL_LABEL = "deep.install"
OLDEST_API = (1, 44)  # Docker 25
TIMEOUT = 60.0
PULL_TIMEOUT = 300.0  # without any progress

type Json = dict[str, Any]


class DockerError(Exception):
    """Docker, or this client, refused."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class NameTaken(DockerError):
    """Another container has this name. Trying again doesn't help."""


class NameBusy(DockerError):
    """A container with this name is just being created or removed. Trying again helps, but maybe not for long: after a
    start on a nearly full disk, Docker 29 can hold names of containers it doesn't show until it is restarted."""


class DockerUnreachable(Exception):
    """No answer, or half of one. The request may have been carried out."""


class DockerTimeout(DockerUnreachable):
    """Connected, but nothing came for too long. Docker may be busy with the request, or be down: systemd can hold its
    socket open meanwhile. version() tells which."""


class _Connection(HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("docker", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class Docker:
    def __init__(self, socket_path: str, install_id: str, timeout: float = TIMEOUT) -> None:
        self._socket_path = socket_path
        self._install_id = install_id
        self._timeout = timeout
        self._prefix = ""

    def version(self) -> Json:
        """Raises DockerError if the engine is too old."""
        info: Json = self._json("GET", "/version")
        if _api(info["ApiVersion"]) < OLDEST_API:
            raise DockerError(400, f"Deep needs Docker 25 or newer, this is {info['Version']}")
        major, minor = max(OLDEST_API, _api(info.get("MinAPIVersion") or "0.0"))
        self._prefix = f"/v{major}.{minor}"
        return info

    def answers(self, seconds: float = 5) -> bool:
        """Whether Docker is there at all. An error is an answer too."""
        try:
            with self._request("GET", "/version", timeout=seconds) as response:
                _parse(response.read())
        except DockerUnreachable:
            return False
        except DockerError:
            return True
        return True

    def inspect(self, name: str) -> Json | None:
        return self._find_one(f"/containers/{quote(name, safe='')}/json")

    def find(self, labels: Mapping[str, str]) -> list[Json]:
        """All containers with these labels, stopped ones too."""
        filters = json.dumps({"label": [f"{k}={v}" for k, v in labels.items()]})
        found: list[Json] = self._json("GET", self._path("/containers/json", all=1, filters=filters))
        return found

    def create(self, name: str, body: Json) -> str:
        """Returns the ID. Repeating it is safe: a container it made earlier is reused.

        That is one with this name, these labels and the same image, command, mounts and network; otherwise NameTaken.
        Nothing else is compared, because a newer Deep may write the same container slightly differently.

        Later steps change the restart policy and start or stop the container, so those are no reason to refuse. The
        policy is set back to the one asked for. Running or stopped is left as it is; who needs one or the other calls
        start() or stop(). A container that was only created isn't started by a reboot, whatever its policy.
        """
        if not self._install_id:
            raise DockerError(403, f"container {name} would belong to no installation")
        body = {**body, "Labels": {**body.get("Labels", {}), INSTALL_LABEL: self._install_id}}
        try:
            made: Json = self._json("POST", self._path("/containers/create", name=name), body)
        except DockerError as e:
            if e.status != 409:
                raise
            return self._reuse(name, body, e.message)
        return str(made["Id"])

    def start(self, name: str) -> None:
        self._send("POST", self._path(f"/containers/{self._own(name)}/start"))

    def stop(self, name: str, seconds: int) -> None:
        """Asks the container to stop and kills it after this many seconds."""
        if container := self._own_or_gone(name):
            path = self._path(f"/containers/{container}/stop", t=seconds)
            self._send("POST", path, timeout=seconds + self._timeout, gone_ok=True)

    def set_restart(self, name: str, policy: str) -> None:
        self._update(self._own(name), policy)

    def remove(self, name: str) -> None:
        """Removes a stopped container. Docker refuses if it runs. Its volumes stay."""
        if container := self._own_or_gone(name):
            self._send("DELETE", self._path(f"/containers/{container}", v=0, force=0), gone_ok=True)

    def logs(self, name: str, tail: int, timeout: float | None = None) -> str:
        path = self._path(f"/containers/{quote(name, safe='')}/logs", stdout=1, stderr=1, tail=tail)
        with self._request("GET", path, timeout=timeout) as response:
            data = response.read()
            if response.headers.get_content_type() == "application/vnd.docker.multiplexed-stream":
                data = b"".join(_frames(data))
        return data.decode(errors="replace")

    def image(self, ref: str) -> Json | None:
        return self._find_one(f"/images/{quote(ref, safe='/:@')}/json")

    def pull(self, ref: str) -> Json:
        """Downloads the image and returns what image() says about it.

        A DockerError has status 404 if the registry answered that it doesn't have the image. Any other status can be
        anything: no network, no access, a wrong clock, a full disk. What it is depends on Docker's version or is only
        in the text.
        """
        if "@" not in ref and ":" not in ref.rsplit("/", 1)[-1]:
            ref += ":latest"  # without a tag Docker would download all of them
        path = self._path("/images/create", fromImage=ref)
        with self._request("POST", path, timeout=PULL_TIMEOUT) as response:
            # Only a marked end shows that Docker finished: read() raises if it is missing, reading by line would not.
            if not response.chunked and response.length is None:
                raise DockerUnreachable("Docker's answer has no marked end")
            lines = response.read().splitlines()
        for line in lines:  # Docker had already answered 200, so a failure is only in here
            if line and (error := _parse(line).get("error")):
                raise DockerError(500, error)
        image = self.image(ref)
        if image is None:
            raise DockerError(500, f"{ref} was downloaded, but is gone")
        return image

    def _reuse(self, name: str, body: Json, conflict: str) -> str:
        there = self.inspect(name)
        if there is None or there["State"]["Status"] in ("removing", "dead"):
            raise NameBusy(409, conflict)
        if different := _differences(body, self.image(body["Image"]), there):
            raise NameTaken(409, f"{conflict} It has other {', '.join(different)}.")
        policy = _policy(body.get("HostConfig", {}))
        if _policy(there["HostConfig"]) != policy:
            self._update(there["Id"], policy)
        return str(there["Id"])

    def _update(self, container: str, policy: str) -> None:
        self._send("POST", self._path(f"/containers/{container}/update"), {"RestartPolicy": {"Name": policy}})

    def _own(self, name: str) -> str:
        """The ID, so that what was checked is also what gets changed."""
        container = self._own_or_gone(name)
        if container is None:
            raise DockerError(404, f"no such container: {name}")
        return container

    def _own_or_gone(self, name: str) -> str | None:
        container = self.inspect(name)
        if container is None:
            return None
        if not self._install_id or _labels(container).get(INSTALL_LABEL) != self._install_id:
            raise DockerError(403, f"container {name} was not created by this Deep")
        return str(container["Id"])

    def _path(self, path: str, **query: str | int) -> str:
        if not self._prefix:
            self.version()
        return self._prefix + path + ("?" + urlencode(query) if query else "")

    def _find_one(self, path: str) -> Json | None:
        try:
            found: Json = self._json("GET", self._path(path))
        except DockerError as e:
            if e.status == 404:
                return None
            raise
        return found

    def _json(self, method: str, path: str, body: Json | None = None) -> Any:
        with self._request(method, path, body) as response:
            return _parse(response.read())

    def _send(
        self, method: str, path: str, body: Json | None = None, timeout: float | None = None, gone_ok: bool = False
    ) -> None:
        try:
            with self._request(method, path, body, timeout) as response:
                response.read()
        except DockerError as e:
            if not (gone_ok and e.status == 404):
                raise

    @contextmanager
    def _request(
        self, method: str, path: str, body: Json | None = None, timeout: float | None = None
    ) -> Iterator[HTTPResponse]:
        timeout = self._timeout if timeout is None else timeout
        connection = _Connection(self._socket_path, timeout)
        try:
            data = None if body is None else json.dumps(body)
            connection.request(method, path, data, {"Content-Type": "application/json"} if data else {})
            response = connection.getresponse()
            if response.status >= 400:
                raise DockerError(response.status, _message(response.read()))
            yield response
        except TimeoutError as e:
            raise DockerTimeout(f"Docker said nothing for {timeout:g} s on {self._socket_path}") from e
        except (OSError, HTTPException) as e:
            raise DockerUnreachable(f"Docker doesn't answer on {self._socket_path}: {e!r}") from e
        finally:
            connection.close()


def _parse(text: bytes) -> Any:
    try:
        return json.loads(text)
    except ValueError as e:
        raise DockerUnreachable(f"Docker's answer was cut off: {e}") from e


def _api(version: str) -> tuple[int, int]:
    major, minor = version.split(".")
    return int(major), int(minor)


def _labels(container: Json) -> dict[str, str]:
    return container["Config"]["Labels"] or {}


def _policy(host: Json) -> str:
    return (host.get("RestartPolicy") or {}).get("Name") or "no"


def _differences(asked: Json, image: Json | None, there: Json) -> list[str]:
    config, host = there["Config"], asked.get("HostConfig", {})
    same = {
        "labels": asked["Labels"].items() <= _labels(there).items(),
        "image": image is not None and image["Id"] == there["Image"],
        "command": _command(asked, (image or {}).get("Config") or {}) == _command(config, {}),
        "mounts": _mounts(host) == _mounts(there["HostConfig"]),
        "network": _network(host) == _network(there["HostConfig"]),
    }
    return [what for what, is_same in same.items() if not is_same]


def _command(config: Json, image: Json) -> tuple[list[str], list[str]]:
    """Entrypoint and command, with what Docker takes from the image if they aren't given."""
    entrypoint, command = config.get("Entrypoint"), config.get("Cmd")
    if not entrypoint:
        command = command or image.get("Cmd")
        entrypoint = image.get("Entrypoint") if entrypoint is None else []
    return entrypoint or [], command or []


def _mounts(host: Json) -> list[str]:
    """In any order. Docker leaves out what is false or empty, or not, depending on its version."""
    mounts = [{k: v for k, v in m.items() if v} for m in host.get("Mounts") or []]
    return sorted(json.dumps(m, sort_keys=True) for m in [*mounts, *(host.get("Binds") or [])])


def _network(host: Json) -> str:
    mode = host.get("NetworkMode") or "default"
    return "bridge" if mode == "default" else str(mode)


def _message(body: bytes) -> str:
    text = body.decode(errors="replace").strip()
    try:
        return str(json.loads(text)["message"])
    except (ValueError, KeyError, TypeError):
        return text


def _frames(data: bytes) -> Iterator[bytes]:
    """Docker mixes both outputs in one stream; each piece has 8 bytes in front, the last 4 being its length."""
    while len(data) >= 8:
        end = 8 + int.from_bytes(data[4:8])
        yield data[8:end]
        data = data[end:]
