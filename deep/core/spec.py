"""How to start a container, in Deep's own small vocabulary. The old version starts the new one from this.

As JSON: {"command": ["agent"], "mounts": ["agent-state", "docker-socket"]}
"""

import re
from dataclasses import asdict, dataclass
from typing import Any

from deep.core.docker import SOCKET, Json

STATE = "/var/lib/deep"
STATE_VOLUME = "deep-agent"
MOUNTS: dict[str, Json] = {
    "agent-state": {"Type": "volume", "Source": STATE_VOLUME, "Target": STATE},
    "agent-state-read-only": {"Type": "volume", "Source": STATE_VOLUME, "Target": STATE, "ReadOnly": True},
    "docker-socket": {"Type": "bind", "Source": SOCKET, "Target": SOCKET},
}
NAME = re.compile(r"deep-([a-z]+)-(\d{4,}-[0-9a-f]{8})")


class SpecError(ValueError):
    """This version can't start such a container. A newer one may."""


@dataclass(frozen=True)
class ContainerSpec:
    command: tuple[str, ...]  # what follows `python -m deep`
    mounts: tuple[str, ...]  # keys of MOUNTS

    def to_json(self) -> Json:
        return {key: list(value) for key, value in asdict(self).items()}


AGENT = ContainerSpec(("agent",), ("agent-state", "docker-socket"))
UPDATER = ContainerSpec(("updater",), ("agent-state", "docker-socket"))
PROBE = ContainerSpec(("probe",), ("agent-state-read-only", "docker-socket"))
REHEARSAL = ContainerSpec(("rehearse",), ("agent-state-read-only", "docker-socket"))


def parse(data: Json) -> ContainerSpec:
    """Raises SpecError for anything it doesn't know: leaving it out could start the container wrongly."""
    if set(data) != {"command", "mounts"}:
        raise SpecError(f"a container needs command and mounts, not {', '.join(sorted(data)) or 'nothing'}")
    spec = ContainerSpec(_texts("command", data["command"]), _texts("mounts", data["mounts"]))
    if not spec.command:
        raise SpecError("the command is empty")
    if unknown := set(spec.mounts) - set(MOUNTS):
        raise SpecError(f"unknown mounts: {', '.join(sorted(unknown))}")
    targets = [MOUNTS[m]["Target"] for m in spec.mounts]
    if len(set(targets)) != len(targets):
        raise SpecError("two mounts have the same place")
    return spec


def container_name(role: str, op_id: str) -> str:
    """Roles are agent, updater, probe and child."""
    return f"deep-{role}-{op_id}"


def to_docker(spec: ContainerSpec, name: str, image: str, version: str, policy: str) -> Json:
    """The body for Docker.create(), which adds the installation's label. The same arguments give the same body.

    The labels with role and operation come from the name, which has to be from container_name(); otherwise SpecError.
    """
    parts = NAME.fullmatch(name)
    if not parts:
        raise SpecError(f"{name} isn't a name that Deep gives")
    return {
        "Image": image,
        "Cmd": list(spec.command),
        "Env": [f"DEEP_CONTAINER={name}"],
        "Labels": {"deep.role": parts[1], "deep.op": parts[2], "deep.version": version},
        "HostConfig": {
            "NetworkMode": "host",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": ""},
            "Mounts": [dict(MOUNTS[m]) for m in spec.mounts],
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}},
            "RestartPolicy": {"Name": policy},
        },
    }


def _texts(key: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SpecError(f"{key} has to be a list of texts")
    return tuple(value)
