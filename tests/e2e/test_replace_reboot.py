"""The machine loses its power at a point of the upgrade. `make e2e` tries the telling points, and all with
DEEP_E2E_ALL=1.

Whoever gets to the point waits there for ever, so if the upgrade goes on at all, the reboot has ended that process.
"""

import time

import pytest

from tests.e2e.points import BROKEN, BROKEN_LIMITS, GOOD, Point, chosen
from tests.e2e.rig import DATA, ENGINE, Rig, wait_for
from tests.e2e.upgrading import ALL, VOLUME, Deep

TELLING = (
    "switching",
    "retire-old:1",  # the old agent has the policy `no`, so Docker leaves it stopped
    "start-new:after",  # the new one was on trial, so Docker leaves it stopped, too
    "keep:after",
    "clean:1",
    "back-start-old:1",
)


def lose_power(deep: Deep, point: str) -> str:
    """At that point. Returns who was waiting there."""
    who = deep.reached(point)
    before = deep.rig.state()[who]
    assert before["State"]["Running"]
    deep.rig.reboot()
    assert deep.rig.sh(f"ls {VOLUME}/hold"), "it was still waiting when the power went"
    after = deep.rig.state().get(who)
    assert not after or after["State"]["StartedAt"] != before["State"]["StartedAt"] or not after["State"]["Running"]
    return who


@pytest.mark.parametrize("point", chosen(*TELLING), ids=str)
def test_the_power_goes(rig: Rig, point: Point) -> None:
    deep = Deep(rig, BROKEN_LIMITS if point.to == BROKEN else {})
    deep.begin(point.to, point.name)
    lose_power(deep, point.name)
    deep.ends("upgraded" if point.to == GOOD else "rolled_back", rebooted=True)


@pytest.mark.parametrize("point", ["rehearsal:before", "rehearsal:after"][0 if ALL else 1 :])
def test_the_power_goes_while_the_new_agent_is_on_trial(rig: Rig, point: str) -> None:
    """That says nothing about the new version, so the updater starts it once more."""
    deep = Deep(rig)
    deep.begin("v2", point)
    assert lose_power(deep, point) == deep.new
    deep.ends("upgraded", rebooted=True)


def test_an_agent_that_docker_had_lost_comes_back_afterwards(rig: Rig) -> None:
    """Docker 29 can start without knowing all its containers, if the disk is nearly full (see test_docker_facts.py).
    The old agent is then replaced while nobody can turn it off, and returns with `always` once Docker finds it again.

    Which containers Docker loses can't be chosen, so its folder is taken away and brought back by hand.
    """
    deep = Deep(rig)
    deep.begin("v2", "switching")
    deep.reached("switching")
    folder = f"{DATA}/containers/{rig.state()[deep.old]['Id']}"
    rig.sh(f"mv {folder} {DATA}/lost")
    rig.reboot()
    assert deep.old not in rig.state()
    wait_for("the new agent to be in charge", lambda: deep.op()["state"] == "done", 90)
    assert deep.op()["result"] == "upgraded"
    assert deep.new in rig.state()
    rig.sh(f"mv {DATA}/lost {folder}")
    rig.reboot()
    found = rig.state()[deep.old]
    assert found["State"]["StartedAt"] > rig.state()[deep.new]["Created"], "Docker should have started it again"
    deep.ends("upgraded", rebooted=True)


@pytest.mark.skipif(ENGINE != "29", reason="only Docker 29 starts like this")
def test_docker_29_starts_without_knowing_its_containers(rig: Rig) -> None:
    """With almost no space it omits some and calls dead ones running, and room alone changes nothing. Which ones is up
    to Docker. The upgrade may have to wait until Docker is restarted, and then ends well."""
    deep = Deep(rig)
    deep.begin("v2", "switching")
    deep.reached("switching")
    names = set(rig.state())
    rig.sh(f"dd if=/dev/zero of={DATA}/room bs=1k count=40 2>/dev/null; sync")
    deep.fill_completely()
    rig.sh(f"rm {DATA}/room; sync; sleep 1")
    rig.reboot()
    time.sleep(3)  # so that whoever really runs has its lock
    now = deep.look()
    ours = (deep.old, deep.new, deep.updater)
    lies = {n for n in ours if n in now.containers and now.containers[n]["State"]["Running"] and n not in now.alive}
    hidden = names - set(now.containers)
    print(f"hidden: {hidden}, wrongly running: {lies}")
    assert hidden or lies, "Docker knows them all, so this proves nothing"
    deep.make_room()
    rig.restart_docker()
    deep.ends("upgraded", rebooted=True)
