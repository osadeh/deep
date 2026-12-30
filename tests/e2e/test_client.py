"""The Docker client against a real engine: from the image Deep ships, over the mounted socket."""

import hashlib
import json
from typing import Any

import pytest

from tests.e2e.rig import IMAGE, Rig, wait_for

SOCKET = "--volume=/var/run/docker.sock:/var/run/docker.sock"

# Just enough of a registry to pull from: it serves what docker save wrote.
REGISTRY = """
import http.server, json, pathlib
root = pathlib.Path("/image")
manifest = json.loads((root / "index.json").read_text())["manifests"][0]

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        kind, name = self.path.split("/")[-2:]
        digest = manifest["digest"] if name == "1" else name
        file = root / "blobs" / digest.replace(":", "/")
        if self.path == "/v2/":
            status, data = 200, b"{}"
        elif file.is_file():
            status, data = 200, file.read_bytes()
        else:
            status, data = 404, b'{"errors": [{"code": "MANIFEST_UNKNOWN", "message": "unknown"}]}'
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        if status != 200:
            self.send_header("Content-Type", "application/json")
        elif kind == "manifests":
            self.send_header("Content-Type", json.loads(data)["mediaType"])
            self.send_header("Docker-Content-Digest", digest)
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(data)
    do_HEAD = do_GET

http.server.ThreadingHTTPServer(("127.0.0.1", 5000), Handler).serve_forever()
"""

LIFE = """
import json, sys
from deep.core.docker import SOCKET, Docker, DockerError

docker, seen = Docker(SOCKET, "test"), {}

def refused(action, *args):
    try:
        action(*args)
    except DockerError as e:
        return e.status
    return "not refused"

def facts(name):
    c = docker.inspect(name)
    return [c["Id"] == box, c["State"]["Running"], c["HostConfig"]["RestartPolicy"]["Name"]]

seen["version"] = "ApiVersion" in docker.version()
seen["no container"] = docker.inspect("box")
seen["no image"] = docker.image("nothing:1")

body = {
    "Image": docker.image("deep:e2e")["Id"],
    "Entrypoint": ["sh", "-c", "echo out; echo err >&2; date +%N > /data/written; exec sleep infinity"],
    "Labels": {"deep.op": "7"},
    "HostConfig": {"Mounts": [{"Type": "volume", "Target": "/data"}]},
}
box = docker.create("box", body)
seen["created again"] = docker.create("box", body) == box
seen["created for another operation"] = refused(docker.create, "box", {**body, "Labels": {"deep.op": "8"}})
seen["created with a difference"] = [
    refused(docker.create, "box", {**body, **change}) for change in (
        {"Image": "other:1"}, {"Entrypoint": ["sh"]}, {"Cmd": ["x"]}, {"HostConfig": {}},
        {"HostConfig": {**body["HostConfig"], "NetworkMode": "host"}},
    )
]
seen["created"] = facts("box")
docker.start("box")
docker.start("box")
docker.set_restart("box", "always")
seen["started"] = facts("box")
docker.create("box", body)
seen["created again while running"] = facts("box")
docker.set_restart("box", "always")
# Defaults that Docker fills in must not look like a difference.
plain = {"Image": "deep:e2e"}
seen["plain"] = docker.create("plain", plain) == docker.create("plain", plain)
docker.remove("plain")
seen["found"] = [c["Id"] == box for c in docker.find({"deep.op": "7"})]
seen["not found"] = docker.find({"deep.op": "8"})
seen["removed while running"] = refused(docker.remove, "box")
docker.set_restart("box", "no")
docker.stop("box", 0)
docker.stop("box", 0)
seen["stopped"] = facts("box")
seen["logs"] = sorted(docker.logs("box", 10).split())
docker.remove("box")
docker.remove("box")
docker.stop("box", 0)
seen["removed"] = docker.inspect("box")

seen["foreign"] = [
    refused(docker.start, "foreign"), refused(docker.stop, "foreign", 0), refused(docker.set_restart, "foreign", "no"),
    refused(docker.remove, "foreign"), refused(docker.create, "foreign", body),
]
print(json.dumps(seen))
"""

PULL = """
import json, sys
from deep.core.docker import SOCKET, Docker, DockerError
docker = Docker(SOCKET, "test")
before = docker.image("127.0.0.1:5000/tiny:1")
image = docker.pull("127.0.0.1:5000/tiny:1")
again = docker.pull("127.0.0.1:5000/tiny:1")

def status(ref):
    try:
        docker.pull(ref)
    except DockerError as e:
        return e.status

print(json.dumps({
    "before": before,
    "again": image["Id"] == again["Id"],
    "labels": image["Config"]["Labels"],
    "missing": [status(f"127.0.0.1:5000/tiny{ref}") for ref in (":2", "@sha256:" + "0" * 64)],
    "no registry": status("127.0.0.1:5001/tiny:1"),
}))
"""

BY_DIGEST = """
import json, sys
from deep.core.docker import SOCKET, Docker
docker = Docker(SOCKET, "test")
ref = "127.0.0.1:5000/tiny@" + sys.argv[1]
before = docker.image(ref)
image = docker.pull(ref)
again = docker.pull(ref)
body = {"Image": ref, "Cmd": ["true"]}
print(json.dumps({
    "before": before,
    "again": image["Id"] == again["Id"],
    "labels": image["Config"]["Labels"],
    "created twice": docker.create("box", body) == docker.create("box", body),
}))
docker.remove("box")
"""


SPEC = """
import json, time
from deep.core.docker import SOCKET, Docker
from deep.core.spec import AGENT, PROBE, container_name, to_docker
docker, seen = Docker(SOCKET, "test"), {}
for role, spec in (("agent", AGENT), ("probe", PROBE)):
    name = container_name(role, "0001-a1b2c3d4")
    body = to_docker(spec, name, "deep:e2e", "1.0.0", "no")
    seen[role] = docker.create(name, body) == docker.create(name, body)
docker.start(name)
while (state := docker.inspect(name)["State"])["Status"] != "exited":
    time.sleep(0.1)
seen["exit"] = [state["ExitCode"], docker.logs(name, 10)]
print(json.dumps(seen))
"""


def ask(rig: Rig, script: str, *args: str) -> Any:
    return json.loads(rig.docker("run", "--rm", "-i", SOCKET, "--entrypoint=python", IMAGE, "-", *args, stdin=script))


def test_the_whole_life_of_a_container(rig: Rig) -> None:
    rig.docker("run", "--detach", "--name=foreign", "--restart=always", "--entrypoint=sleep", IMAGE, "infinity")
    rig.docker("commit", "foreign", "other:1")
    foreign = rig.state()["foreign"]
    seen = ask(rig, LIFE)
    assert seen == {
        "version": True,
        "no container": None,
        "no image": None,
        "created again": True,
        "created for another operation": 409,
        "created with a difference": [409, 409, 409, 409, 409],
        "created": [True, False, "no"],
        "started": [True, True, "always"],
        "created again while running": [True, True, "no"],
        "plain": True,
        "found": [True],
        "not found": [],
        "removed while running": 409,
        "stopped": [True, False, "no"],
        "logs": ["err", "out"],
        "removed": None,
        "foreign": [403, 403, 403, 403, 409],
    }
    assert rig.state() == {"foreign": foreign}
    assert rig.sh("cat /var/lib/docker/volumes/*/_data/written"), "removing a container must leave its volume"


def test_a_container_from_a_spec_works_and_can_be_created_again(rig: Rig) -> None:
    """The engine may write the body back differently, and the few rights have to be enough for the probe."""
    assert ask(rig, SPEC) == {"agent": True, "probe": True, "exit": [0, ""]}


def start_registry(rig: Rig) -> None:
    rig.sh("""
        mkdir -p /tmp/tiny
        echo hello > /tmp/tiny/file
        tar -c -C /tmp/tiny file | docker import --change 'LABEL made=here' - 127.0.0.1:5000/tiny:1
        docker volume create image
        docker save 127.0.0.1:5000/tiny:1 | tar -x -C /var/lib/docker/volumes/image/_data
        docker rmi 127.0.0.1:5000/tiny:1
    """)
    registry = ("--network=host", "--volume=image:/image", "--entrypoint=python", IMAGE, "-c", REGISTRY)
    rig.docker("run", "--detach", "--name=registry", *registry)
    wait_for("the registry", lambda: rig.sh("nc -z 127.0.0.1 5000 && echo up || true"))


def test_pull(rig: Rig) -> None:
    start_registry(rig)
    assert ask(rig, PULL) == {
        "before": None,
        "again": True,
        "labels": {"made": "here"},
        "missing": [404, 404],
        "no registry": 500,
    }


@pytest.mark.parametrize("kind", ["one platform", "an index of platforms"])
def test_pull_by_digest(rig: Rig, kind: str) -> None:
    """A release names its image by the digest of an index, so that it is the same for every kind of processor."""
    start_registry(rig)
    folder = "/var/lib/docker/volumes/image/_data"
    manifest = json.loads(rig.sh(f"cat {folder}/index.json"))["manifests"][0]
    digest = manifest["digest"]
    if kind != "one platform":
        arch = rig.docker("version", "--format={{.Server.Arch}}")
        entry = {k: manifest[k] for k in ("mediaType", "digest", "size")}
        entry["platform"] = {"os": "linux", "architecture": arch}
        media = "application/vnd.oci.image.index.v1+json"
        index = json.dumps({"schemaVersion": 2, "mediaType": media, "manifests": [entry]})
        digest = f"sha256:{hashlib.sha256(index.encode()).hexdigest()}"
        rig.sh(f"cat > {folder}/blobs/{digest.replace(':', '/')}", stdin=index)
    seen = ask(rig, BY_DIGEST, digest)
    assert seen == {"before": None, "again": True, "labels": {"made": "here"}, "created twice": True}
