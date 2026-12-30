"""The rig itself works, so that a failure elsewhere is about Deep or Docker."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.e2e.rig import (
    BALLAST,
    IMAGE,
    ROOT,
    UNIT_IMAGE,
    VARIANTS,
    Rig,
    RigError,
    context,
    endpoint,
    lock,
    wait_for,
)

SOCKET = "--volume=/var/run/docker.sock:/var/run/docker.sock"
SLEEP = ("--entrypoint=sleep", IMAGE, "infinity")


def running(rig: Rig, name: str) -> bool:
    return bool(rig.state()[name]["State"]["Running"])


def test_probe_reaches_docker(rig: Rig) -> None:
    assert rig.docker("run", "--rm", SOCKET, IMAGE, "probe") == ""


def test_probe_says_why_it_fails(rig: Rig) -> None:
    with pytest.raises(RigError) as e:
        rig.docker("run", "--rm", IMAGE, "probe")
    assert "/var/run/docker.sock" in json.loads(str(e.value).splitlines()[1])["reason"]


def test_unit_suite_on_the_shipped_python(rig: Rig) -> None:
    rig.load(UNIT_IMAGE)
    rig.docker("run", "--rm", UNIT_IMAGE)


@pytest.mark.parametrize("hard", [True, False])
def test_reboot_keeps_an_always_container(rig: Rig, hard: bool) -> None:
    rig.docker("run", "--detach", "--name=stays", "--restart=always", *SLEEP)
    rig.docker("run", "--detach", "--name=ends", "--restart=no", *SLEEP)
    before = rig.state()["stays"]
    rig.reboot(hard)
    wait_for("the container", lambda: running(rig, "stays"))
    after = rig.state()["stays"]
    assert after["Id"] == before["Id"]
    assert after["State"]["StartedAt"] != before["State"]["StartedAt"]
    assert not running(rig, "ends")


def test_a_crash_is_restarted(rig: Rig) -> None:
    rig.docker("run", "--detach", "--name=stays", "--restart=always", *SLEEP)
    rig.crash("stays")
    wait_for("the restart", lambda: rig.state()["stays"]["RestartCount"] == 1 and running(rig, "stays"))


@pytest.mark.parametrize("live_restore", [True, False])
def test_docker_can_be_restarted(rig: Rig, live_restore: bool) -> None:
    rig.docker("run", "--detach", "--name=stays", "--restart=always", *SLEEP)
    pid = rig.state()["stays"]["State"]["Pid"]
    rig.restart_docker(live_restore)
    wait_for("the container", lambda: running(rig, "stays"))
    assert (rig.state()["stays"]["State"]["Pid"] == pid) == live_restore


def test_full_disk_and_reset(rig: Rig) -> None:
    rig.docker("volume", "create", "data")
    rig.fill_disk()
    with pytest.raises(RigError, match="No space left"):
        rig.sh("dd if=/dev/zero of=/var/lib/docker/volumes/data/_data/file bs=4k count=1")
    rig.reset()
    rig.sh(f"[ ! -e {BALLAST} ]")
    assert rig.docker("volume", "ls", "-q") == ""


SPACE = """
from pathlib import Path
from deep.core.space import Space
space = Space(Path("/var/lib/deep"))
print(space.free(), space.available())
"""


def test_free_disk_is_what_deep_sees(rig: Rig) -> None:
    """In a container that runs already, and without docker exec: on Docker 29 both need space themselves."""
    rig.docker("run", "--detach", "--name=box", "--volume=deep-agent:/var/lib/deep", *SLEEP)
    inside = f"nsenter -t {rig.state()['box']['State']['Pid']} -m sh -c 'cd /app && exec python -'"
    for leave in (None, 100 << 20, 0):
        if leave is not None:
            rig.fill_disk(leave)
        seen = [int(n) for n in rig.sh(inside, stdin=SPACE).split()]
        assert seen == pytest.approx([rig.free_disk()] * 2, abs=1 << 20)


def test_a_container_that_disappears_meanwhile(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """After it was listed, and before Docker is asked about it."""
    for name in ("stays", "goes"):
        rig.docker("create", f"--name={name}", *SLEEP)
    removed: list[str] = []
    docker = rig.docker

    def and_then_one_goes(*args: str) -> str:
        said = docker(*args)
        if args[0] == "ps" and not removed:
            removed.append(docker("rm", "goes"))
        return said

    monkeypatch.setattr(rig, "docker", and_then_one_goes)
    assert set(rig.state()) == {"stays"}
    assert removed


def test_reset_brings_all_images_back(rig: Rig) -> None:
    """Also if a name was moved: then the names alone look right."""
    before = rig.images()
    assert [line.split()[0] for line in before] == sorted([IMAGE, *(f"deep:{v}" for v in VARIANTS)])
    for image in before:
        rig.docker("import", "-", image.split()[0], stdin=bytes(1024))
    rig.docker("import", "-", "other:1", stdin=bytes(1024))
    rig.reset()
    assert rig.images() == before


def test_a_disk_that_did_not_fill_is_an_error(rig: Rig) -> None:
    rig.sh(f"mkdir {BALLAST}")
    try:
        with pytest.raises(RigError, match="the disk isn't full"):
            rig.fill_disk(leave=1 << 20)
    finally:
        rig.sh(f"rmdir {BALLAST}")


def test_the_lock_is_the_same_in_every_shell(rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process that started the workers holds it."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(RigError, match="another make e2e is running"):
        lock().close()


# Nothing listens there. It is refused without trying.
FAR = "tcp://127.0.0.1:1"


@pytest.mark.parametrize("how", ["DOCKER_HOST", "DOCKER_CONTEXT", "current context"])
def test_a_docker_elsewhere_is_refused(rig: Rig, tmp_path: Path, how: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_")} | {"DOCKER_CONFIG": str(tmp_path)}
    subprocess.run(["docker", "context", "create", "far", f"--docker=host={FAR}"], env=env, check=True)
    if how == "current context":
        (tmp_path / "config.json").write_text('{"currentContext": "far"}')
    else:
        env[how] = FAR if how == "DOCKER_HOST" else "far"
    code = "from tests.e2e.rig import host; host('ps')"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert f"own Docker, not on {FAR}" in done.stderr


def test_the_docker_stays_the_same(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    assert endpoint().startswith("unix:///")
    monkeypatch.setenv("DOCKER_HOST", FAR)
    assert rig.sh("echo here") == "here"
    assert rig.log()


def test_the_build_sees_only_what_it_needs(rig: Rig) -> None:
    rig.sh("mkdir -p /tmp/build; rm -rf /tmp/build/*; tar -x -C /tmp/build", stdin=context(".dockerignore", "deep"))
    rig.sh(f"""
        cd /tmp/build
        mkdir -p data deep/core/__pycache__
        touch .env data/secret deep/core/__pycache__/x.pyc
        printf 'FROM {IMAGE}\\nCOPY . /seen\\n' > Dockerfile
        docker build -q -t seen:1 . >/dev/null
    """)
    seen = rig.docker("run", "--rm", "--entrypoint=find", "seen:1", "/seen", "-type", "f").split()
    assert "/seen/deep/core/docker.py" in seen
    assert [s for s in seen if not s.startswith("/seen/deep/") or "__pycache__" in s] == []
