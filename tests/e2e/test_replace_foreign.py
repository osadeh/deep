"""Deep never changes what it didn't create. Every upgrade in these tests has some of others' containers next to it, and
Deep.ends() compares them; here are more of them, and some that are in the way."""

from typing import Any

import pytest

from tests.e2e.rig import Rig
from tests.e2e.upgrading import Deep

MORE = """
docker network create --label=deep.install=another their-net >/dev/null
docker volume create --label=deep.role=agent labelled >/dev/null
docker run --detach --name=networked --network=their-net --volume=/anonymous --volume=labelled:/data \
    --entrypoint=sh deep:v1 -c 'echo mine > /data/file; exec sleep infinity'
docker run --detach --name=paused --label=deep.role=probe --entrypoint=sleep deep:v1 infinity
docker pause paused
docker run --name=ended --restart=no --entrypoint=true deep:v1
"""
OTHERS = """
docker network inspect their-net
docker volume inspect labelled
docker exec networked cat /data/file
docker diff ended
"""


def others(rig: Rig) -> list[Any]:
    containers = {name: c for name, c in rig.state().items() if name in ("networked", "paused", "ended")}
    assert len(containers) == 3
    for c in containers.values():
        c["Mounts"].sort(key=lambda mount: str(mount["Destination"]))  # Docker lists them in any order
    return [containers, rig.sh(OTHERS)]


@pytest.mark.parametrize(("to", "result"), [("v2", "upgraded"), ("dies-late", "rolled_back")])
def test_others_are_left_alone(rig: Rig, to: str, result: str) -> None:
    rig.sh(MORE)
    before = others(rig)
    deep = Deep(rig)
    deep.begin(to)
    deep.ends(result)
    assert others(rig) == before


@pytest.mark.parametrize("role", ["agent", "updater", "probe"])
def test_a_name_that_is_taken(rig: Rig, role: str) -> None:
    """Deep gives up, instead of removing or using what isn't its own."""
    deep = Deep(rig)
    started = deep.started_at(deep.old)
    deep.begin("v2", "pull:before")
    deep.reached("pull:before")
    name = deep.new.replace("agent", role, 1)
    made = rig.docker("run", "--detach", f"--name={name}", "--entrypoint=sleep", "deep:v1", "infinity")
    before = rig.state()[name]
    deep.go_on()
    deep.ends("not_started")
    assert rig.state()[name] == before
    assert before["Id"] == made
    assert name in deep.op()["reason"]
    assert deep.started_at(deep.old) == started


def test_the_check_would_notice(rig: Rig) -> None:
    """A comparison that can't fail would prove nothing."""
    deep = Deep(rig)
    deep.begin("dies-late", "try:before")
    deep.reached("try:before")
    rig.docker("update", "--restart=no", "recipes")
    deep.go_on()
    with pytest.raises(AssertionError, match="others' containers are different"):
        deep.ends("rolled_back", settles=3)
