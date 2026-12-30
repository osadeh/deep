"""The Docker client: what it refuses, what it may repeat, and what it makes of bad answers."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from deep.core.docker import (
    INSTALL_LABEL,
    Docker,
    DockerError,
    DockerTimeout,
    DockerUnreachable,
    NameBusy,
    NameTaken,
)
from tests.unit.docker_server import DockerServer

OURS = {INSTALL_LABEL: "ours"}
CHANGES: dict[str, Callable[[Docker], object]] = {
    "start": lambda d: d.start("box"),
    "stop": lambda d: d.stop("box", 5),
    "set_restart": lambda d: d.set_restart("box", "no"),
    "remove": lambda d: d.remove("box"),
}


@pytest.fixture
def docker(server: DockerServer) -> Docker:
    return Docker(server.path, "ours")


# Rule 5: what Deep didn't create is never changed.


@pytest.mark.parametrize("labels", [None, {}, {INSTALL_LABEL: "another"}, {"deep.role": "agent"}])
@pytest.mark.parametrize("change", CHANGES)
def test_a_container_that_is_not_ours_is_never_changed(
    server: DockerServer, docker: Docker, change: str, labels: dict[str, str] | None
) -> None:
    server.container("box", labels)
    with pytest.raises(DockerError) as e:
        CHANGES[change](docker)
    assert e.value.status == 403
    assert server.changes == []


@pytest.mark.parametrize("labels", [{}, {INSTALL_LABEL: ""}])
def test_without_an_install_id_nothing_is_ours(server: DockerServer, labels: dict[str, str]) -> None:
    server.container("box", labels)
    with pytest.raises(DockerError):
        Docker(server.path, "").remove("box")
    assert server.changes == []


def test_a_change_goes_to_the_container_that_was_checked(server: DockerServer, docker: Docker) -> None:
    """By ID: the name may belong to another container a moment later."""
    server.container("box", OURS, "checked")
    server.on("POST", "/containers/checked/start", 204)
    server.on("POST", "/containers/checked/stop", 204)
    server.on("POST", "/containers/checked/update", body={"Warnings": None})
    server.on("DELETE", "/containers/checked", 204)
    for change in CHANGES.values():
        change(docker)
    start, stop, update, remove = server.changes
    assert start.path == "/containers/checked/start"
    assert (stop.path, stop.query) == ("/containers/checked/stop", {"t": "5"})
    assert (update.path, update.body) == ("/containers/checked/update", {"RestartPolicy": {"Name": "no"}})
    assert remove.path == "/containers/checked"
    assert remove.query.get("v", "0") == "0", "its volumes must stay"
    assert remove.query.get("force", "0") == "0", "a running container must be stopped first"


# Repeating a step.


def test_already_started_and_already_stopped_are_success(server: DockerServer, docker: Docker) -> None:
    server.container("box", OURS)
    server.on("POST", "/containers/id1/start", 304)
    server.on("POST", "/containers/id1/stop", 304)
    docker.start("box")
    docker.stop("box", 5)
    assert len(server.changes) == 2


@pytest.mark.parametrize("change", ["stop", "remove"])
@pytest.mark.parametrize("gone", ["before", "after the check"])
def test_already_gone_is_success(server: DockerServer, docker: Docker, change: str, gone: str) -> None:
    if gone == "after the check":
        server.container("box", OURS)
    CHANGES[change](docker)
    assert len(server.changes) == (0 if gone == "before" else 1)


@pytest.mark.parametrize("change", ["start", "set_restart"])
@pytest.mark.parametrize("gone", ["before", "after the check"])
def test_what_is_gone_cannot_be_started(server: DockerServer, docker: Docker, change: str, gone: str) -> None:
    if gone == "after the check":
        server.container("box", OURS)
    with pytest.raises(DockerError) as e:
        CHANGES[change](docker)
    assert e.value.status == 404


@pytest.mark.parametrize("change", CHANGES)
def test_a_refusal_by_docker_is_not_success(server: DockerServer, docker: Docker, change: str) -> None:
    server.container("box", OURS)
    for method, path in [("POST", "/start"), ("POST", "/stop"), ("POST", "/update"), ("DELETE", "")]:
        server.on(method, f"/containers/id1{path}", 409, {"message": "it is busy"})
    with pytest.raises(DockerError, match="it is busy") as e:
        CHANGES[change](docker)
    assert e.value.status == 409


# Creating.


def test_create_always_adds_our_label(server: DockerServer, docker: Docker) -> None:
    server.on("POST", "/containers/create", 201, {"Id": "new", "Warnings": []})
    body = {"Image": "deep:1", "Labels": {"deep.op": "7", INSTALL_LABEL: "another"}}
    assert docker.create("box", body) == "new"
    [sent] = server.changes
    assert sent.query == {"name": "box"}
    assert sent.body == {"Image": "deep:1", "Labels": {"deep.op": "7", INSTALL_LABEL: "ours"}}


def test_create_reuses_its_own_container(server: DockerServer, docker: Docker) -> None:
    server.on("POST", "/containers/create", 409, {"message": "the name is taken"})
    server.container("box", {**OURS, "deep.op": "7", "from.the.image": "x"}, "earlier")
    assert docker.create("box", {"Image": "deep:1", "Labels": {"deep.op": "7"}}) == "earlier"


@pytest.mark.parametrize("labels", [None, {"deep.op": "7"}, {INSTALL_LABEL: "another", "deep.op": "7"}, OURS])
def test_create_refuses_a_taken_name(server: DockerServer, docker: Docker, labels: dict[str, str] | None) -> None:
    server.on("POST", "/containers/create", 409, {"message": "the name is taken"})
    server.container("box", labels)
    with pytest.raises(NameTaken, match=r"the name is taken.*labels") as e:
        docker.create("box", {"Image": "deep:1", "Labels": {"deep.op": "7"}})
    assert e.value.status == 409
    assert [r.path for r in server.changes] == ["/containers/create"]


VOLUME = {"Type": "volume", "Source": "state", "Target": "/state"}
SPEC = {"Image": "deep:1", "HostConfig": {"NetworkMode": "host", "Mounts": [VOLUME]}}


def taken_by_ours(server: DockerServer, status: str = "created", **host: Any) -> None:
    server.on("POST", "/containers/create", 409, {"message": "the name is taken"})
    server.on("POST", "/containers/id1/update", body={"Warnings": None})
    server.container("box", OURS, status=status, **{"NetworkMode": "host", "Mounts": [VOLUME], **host})
    config = {"Entrypoint": ["python", "-m", "deep"]}
    server.on("GET", "/images/deep:2/json", body={"Id": "sha256:two", "Config": config})


@pytest.mark.parametrize(
    ("change", "what"),
    [
        ({"Image": "deep:2"}, "image"),
        ({"Image": "deep:gone"}, "image"),
        ({"Cmd": ["agent"]}, "command"),
        ({"Entrypoint": ["sleep"]}, "command"),
        ({"HostConfig": {"NetworkMode": "none", "Mounts": [VOLUME]}}, "network"),
        ({"HostConfig": {"Mounts": [VOLUME]}}, "network"),
        ({"HostConfig": {"NetworkMode": "host"}}, "mounts"),
        ({"HostConfig": {"NetworkMode": "host", "Mounts": [{**VOLUME, "ReadOnly": True}]}}, "mounts"),
        ({"HostConfig": {"NetworkMode": "host", "Mounts": [VOLUME], "Binds": ["/:/host"]}}, "mounts"),
    ],
)
def test_create_refuses_its_own_container_if_it_is_different(
    server: DockerServer, docker: Docker, change: dict[str, object], what: str
) -> None:
    taken_by_ours(server)
    assert docker.create("box", SPEC) == "id1"
    with pytest.raises(NameTaken, match=what):
        docker.create("box", SPEC | change)
    assert {r.path for r in server.changes} == {"/containers/create"}


@pytest.mark.parametrize("status", ["created", "running", "exited"])
def test_create_sets_the_policy_back_and_leaves_the_rest(server: DockerServer, docker: Docker, status: str) -> None:
    taken_by_ours(server, status, RestartPolicy={"Name": "always", "MaximumRetryCount": 0})
    assert docker.create("box", SPEC) == "id1"
    _, update = server.changes
    assert (update.path, update.body) == ("/containers/id1/update", {"RestartPolicy": {"Name": "no"}})


@pytest.mark.parametrize("status", [None, "removing", "dead"])
def test_a_name_in_use_for_a_moment_is_another_error(server: DockerServer, docker: Docker, status: str | None) -> None:
    """While Docker is creating a container its name is taken, but it isn't there yet."""
    server.on("POST", "/containers/create", 409, {"message": "the name is taken"})
    if status:
        taken_by_ours(server, status)
    with pytest.raises(NameBusy, match="the name is taken"):
        docker.create("box", SPEC)


def test_create_needs_an_install_id(server: DockerServer) -> None:
    server.on("POST", "/containers/create", 201, {"Id": "new", "Warnings": []})
    with pytest.raises(DockerError) as e:
        Docker(server.path, "").create("box", SPEC)
    assert e.value.status == 403
    assert server.requests == []


# The engine's version.


@pytest.mark.parametrize(
    ("oldest", "used"), [("1.24", "1.44"), ("1.44", "1.44"), ("1.50", "1.50"), ("1.100", "1.100"), (None, "1.44")]
)
def test_uses_the_oldest_api_that_both_know(
    server: DockerServer, docker: Docker, oldest: str | None, used: str
) -> None:
    info = {"Version": "99", "ApiVersion": "1.120"} | ({"MinAPIVersion": oldest} if oldest else {})
    server.on("GET", "/version", body=info)
    docker.inspect("box")
    assert [(r.path, r.api) for r in server.requests] == [("/version", ""), ("/containers/box/json", used)]


@pytest.mark.parametrize("api", ["1.43", "1.9"])
def test_an_old_engine_is_refused_before_anything_else(server: DockerServer, docker: Docker, api: str) -> None:
    server.on("GET", "/version", body={"Version": "24.0.9", "ApiVersion": api, "MinAPIVersion": "1.5"})
    server.container("box", OURS)
    with pytest.raises(DockerError, match=r"Docker 25.*24\.0\.9"):
        docker.start("box")
    assert {r.path for r in server.requests} == {"/version"}


# Bad answers. Taking half an answer for a whole one leads to a wrong decision later.


def test_nobody_listens(tmp_path: Path) -> None:
    with pytest.raises(DockerUnreachable):
        Docker(str(tmp_path / "none.sock"), "ours").version()


@pytest.mark.parametrize("framing", ["length", "chunked", "close"])
def test_an_answer_cut_off_is_unreachable(server: DockerServer, docker: Docker, framing: str) -> None:
    server.on("GET", "/containers/box/json", body=b'{"Id": "id1", "Con', cut=True, framing=framing)
    with pytest.raises(DockerUnreachable):
        docker.inspect("box")


def test_silence_is_not_the_same_as_nobody_there(server: DockerServer, tmp_path: Path) -> None:
    server.on("GET", "/version", delay=0.5, body={})
    with pytest.raises(DockerTimeout):
        Docker(server.path, "ours", timeout=0.1).version()
    with pytest.raises(DockerUnreachable) as e:
        Docker(str(tmp_path / "none.sock"), "ours", timeout=0.1).version()
    assert not isinstance(e.value, DockerTimeout)


@pytest.mark.parametrize(
    ("answer", "answers"),
    [({}, True), ({"status": 500}, True), ({"cut": True}, False), ({"delay": 0.3}, False)],
)
def test_whether_docker_answers_at_all(server: DockerServer, docker: Docker, answer: Any, answers: bool) -> None:
    server.on("GET", "/version", body={"message": "anything"}, **answer)
    assert docker.answers(seconds=0.1) == answers


def test_nobody_answers(tmp_path: Path) -> None:
    assert not Docker(str(tmp_path / "none.sock"), "ours").answers()


def test_stop_waits_longer_than_the_container_may_take(server: DockerServer) -> None:
    server.container("box", OURS)
    server.on("POST", "/containers/id1/stop", 204, delay=0.8)
    Docker(server.path, "ours", timeout=0.4).stop("box", 1)
    with pytest.raises(DockerTimeout):
        Docker(server.path, "ours", timeout=0.4).stop("box", 0)


def test_a_failure_while_looking_is_not_absence(server: DockerServer, docker: Docker) -> None:
    server.on("GET", "/containers/box/json", 500, b"plain text")
    with pytest.raises(DockerError, match="plain text") as e:
        docker.inspect("box")
    assert e.value.status == 500
    with pytest.raises(DockerError):
        docker.remove("box")


# Pulling.

PROGRESS = b'{"status": "Pulling from deep"}\r\n{"status": "Downloading", "id": "a1"}\r\n'


def test_pull_returns_the_image(server: DockerServer, docker: Docker) -> None:
    server.on("POST", "/images/create", body=PROGRESS, framing="chunked")
    server.on("GET", "/images/127.0.0.1:5000/deep:latest/json", body={"Id": "sha256:new"})
    assert docker.pull("127.0.0.1:5000/deep")["Id"] == "sha256:new"
    assert server.changes[0].query == {"fromImage": "127.0.0.1:5000/deep:latest"}, "without a tag Docker pulls them all"


def test_pull_by_digest(server: DockerServer, docker: Docker) -> None:
    ref = f"127.0.0.1:5000/deep@sha256:{'0' * 64}"
    server.on("POST", "/images/create", body=PROGRESS, framing="chunked")
    server.on("GET", f"/images/{ref}/json", body={"Id": "sha256:new"})
    assert docker.pull(ref)["Id"] == "sha256:new"
    assert server.changes[0].query == {"fromImage": ref}


def test_an_error_inside_a_good_answer_is_an_error(server: DockerServer, docker: Docker) -> None:
    failed = json.dumps({"errorDetail": {"message": "no space left"}, "error": "no space left"}).encode()
    server.on("POST", "/images/create", body=PROGRESS + failed + b"\r\n", framing="chunked")
    server.on("GET", "/images/deep:1/json", body={"Id": "sha256:old"})
    with pytest.raises(DockerError, match="no space left"):
        docker.pull("deep:1")


@pytest.mark.parametrize("end", [b"", b'{"status": "Downl'], ids=["between lines", "inside a line"])
@pytest.mark.parametrize("before", ["no image", "an older image"])
@pytest.mark.parametrize("framing", ["chunked", "close"])
def test_a_download_cut_off_is_not_success(
    server: DockerServer, docker: Docker, before: str, end: bytes, framing: str
) -> None:
    server.on("POST", "/images/create", body=PROGRESS + end, framing=framing, cut=True)
    if before == "an older image":
        server.on("GET", "/images/deep:1/json", body={"Id": "sha256:old"})
    with pytest.raises(DockerUnreachable):
        docker.pull("deep:1")


# Logs.


def frame(stream: int, text: bytes) -> bytes:
    return bytes([stream, 0, 0, 0]) + len(text).to_bytes(4) + text


def test_logs_of_both_outputs_are_joined(server: DockerServer, docker: Docker) -> None:
    accent = "é".encode()
    data = frame(1, b"one\n") + frame(2, b"x" * 300 + b"\n") + frame(1, accent[:1]) + frame(1, accent[1:])
    server.on("GET", "/containers/box/logs", body=data, content_type="application/vnd.docker.multiplexed-stream")
    assert docker.logs("box", 20) == "one\n" + "x" * 300 + "\né"
    assert server.requests[-1].query["tail"] == "20"


def test_logs_of_a_terminal_are_left_as_they_are(server: DockerServer, docker: Docker) -> None:
    text = b"\x01\x00\x00\x00 looks like a frame"
    server.on("GET", "/containers/box/logs", body=text, content_type="application/vnd.docker.raw-stream")
    assert docker.logs("box", 20) == text.decode()
