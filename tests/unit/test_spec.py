"""The old version starts the new one from a spec, so what it doesn't understand it must refuse."""

import json
from typing import Any

import pytest

from deep.core.docker import INSTALL_LABEL, Docker, DockerError
from deep.core.spec import AGENT, PROBE, UPDATER, ContainerSpec, SpecError, container_name, parse, to_docker
from tests.unit.docker_server import DockerServer

GOOD = {"command": ["agent"], "mounts": ["agent-state", "docker-socket"]}
NAME = "deep-agent-0007-a1b2c3d4"


def body(spec: ContainerSpec = AGENT, name: str = NAME, policy: str = "always") -> dict[str, Any]:
    return to_docker(spec, name, "sha256:one", "1.2.0", policy)


@pytest.mark.parametrize("spec", [AGENT, UPDATER, PROBE])
def test_what_is_written_can_be_read(spec: ContainerSpec) -> None:
    assert parse(json.loads(json.dumps(spec.to_json()))) == spec


@pytest.mark.parametrize(
    "change",
    [
        {"privileged": True},
        {"mounts": ["agent-state", "host-root"]},
        {"mounts": ["agent-state", "agent-state"]},
        {"mounts": ["agent-state", "agent-state-read-only"]},
        {"mounts": "agent-state"},
        {"mounts": [{"Type": "bind"}]},
        {"command": []},
        {"command": "agent"},
        {"command": [1]},
        {"command": None},
    ],
)
def test_what_it_does_not_know_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(SpecError):
        parse({**GOOD, **change})


@pytest.mark.parametrize("missing", GOOD)
def test_a_missing_key_is_refused(missing: str) -> None:
    with pytest.raises(SpecError):
        parse({k: v for k, v in GOOD.items() if k != missing})


def test_the_container_has_few_rights() -> None:
    host = body()["HostConfig"]
    assert host["NetworkMode"] == "host"
    assert host["CapDrop"] == ["ALL"]
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["ReadonlyRootfs"] is True
    assert host["Tmpfs"] == {"/tmp": ""}
    assert host["LogConfig"] == {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}
    assert host["RestartPolicy"] == {"Name": "always"}
    assert "Binds" not in host, "they create a missing folder instead of failing"
    assert "Privileged" not in host


def test_only_the_probe_has_the_state_read_only() -> None:
    def read_only(spec: ContainerSpec) -> list[bool]:
        return [m.get("ReadOnly", False) for m in body(spec)["HostConfig"]["Mounts"] if m["Type"] == "volume"]

    assert [read_only(s) for s in (AGENT, UPDATER, PROBE)] == [[False], [False], [True]]


def test_name_and_labels_agree() -> None:
    name = container_name("updater", "0007-a1b2c3d4")
    made = body(UPDATER, name)
    assert made["Env"] == [f"DEEP_CONTAINER={name}"]
    assert made["Labels"] == {"deep.role": "updater", "deep.op": "0007-a1b2c3d4", "deep.version": "1.2.0"}
    assert made["Cmd"] == ["updater"]


@pytest.mark.parametrize("name", ["recipes", "deep-agent", "deep-agent-7", f"x{NAME}", f"{NAME}\n"])
def test_a_name_that_deep_would_not_give(name: str) -> None:
    with pytest.raises(SpecError):
        body(name=name)


def test_the_same_spec_gives_the_same_body() -> None:
    assert body() == body()
    changed = body()
    changed["HostConfig"]["Mounts"][0]["Source"] = "other"
    assert body() != changed, "a body doesn't share anything with the next one"


@pytest.mark.parametrize("spec", [AGENT, PROBE])
def test_a_retry_is_not_refused(server: DockerServer, spec: ContainerSpec) -> None:
    server.on("POST", "/containers/create", 409, {"message": "the name is taken"})
    made = body(spec)
    image = {"Id": "sha256:one", "Config": {"Entrypoint": ["python", "-m", "deep"], "Cmd": None}}
    there = {
        "Id": "earlier",
        "Image": "sha256:one",
        "State": {"Status": "created"},
        "Config": {
            "Labels": {**made["Labels"], INSTALL_LABEL: "ours"},
            "Entrypoint": ["python", "-m", "deep"],
            "Cmd": list(spec.command),
        },
        "HostConfig": made["HostConfig"],
    }
    server.on("GET", "/images/sha256:one/json", body=image)
    server.on("GET", f"/containers/{NAME}/json", body=there)
    docker = Docker(server.path, "ours")
    assert docker.create(NAME, body(spec)) == "earlier"
    with pytest.raises(DockerError):
        docker.create(NAME, body(UPDATER))
