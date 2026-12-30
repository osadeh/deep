"""Whoever acts dies at a point of the upgrade, on real Docker. `make e2e` tries the telling points.

With DEEP_E2E_ALL=1 these are all points: before, during and after each step, and each new state.
"""

import pytest

from tests.e2e.points import BROKEN, BROKEN_LIMITS, GOOD, Point, chosen
from tests.e2e.rig import Rig, wait_for
from tests.e2e.upgrading import ALL, KILLED, Deep

TELLING = (
    "try:1",  # a probe is left over
    "create-updater:after",
    "switching",  # the old agent dies when it isn't responsible any more
    "retire-old:1",  # it has the policy `no`, but still runs
    "retire-old:after",  # no agent runs
    "start-new:after",
    "keep:after",  # the new agent is permanent, but the journal doesn't know
    "clean:1",
    "back-stop-new:after",
    "back-start-old:1",
    "back-clean:2",
)


@pytest.mark.parametrize("point", chosen(*TELLING), ids=str)
def test_whoever_acts_dies(rig: Rig, point: Point) -> None:
    deep = Deep(rig, BROKEN_LIMITS if point.to == BROKEN else {})
    deep.begin(point.to, point.name, "exit")
    died = deep.reached(point.name)
    assert deep.deaths(died).count(KILLED) == 1, "Docker hasn't seen it die"
    deep.ends("upgraded" if point.to == GOOD else "rolled_back")
    assert deep.deaths(died).count(KILLED) == 1


@pytest.mark.parametrize("point", ["rehearsal:before", "rehearsal:after"][0 if ALL else 1 :])
def test_the_new_agent_dies_on_trial(rig: Rig, point: str) -> None:
    """Nobody can tell this from a bad version, so the old one returns."""
    deep = Deep(rig)
    deep.begin("v2", point, "exit")
    assert deep.reached(point) == deep.new
    assert deep.deaths(deep.new) == [KILLED]
    deep.ends("rolled_back")
    assert "ended by itself" in deep.op()["reason"]


@pytest.mark.parametrize(
    ("point", "who", "result"),
    [
        ("hand-over:0", "updater", "upgraded"),  # it is ready, but idle
        ("clean:0", "updater", "upgraded"),
        ("back-check-old:0", "old", "rolled_back"),
    ][0 if ALL else 2 :],
)
def test_the_other_one_dies(rig: Rig, point: str, who: str, result: str) -> None:
    """While one acts, the one that stands by is killed from outside."""
    to = BROKEN if point.startswith("back-") else GOOD
    point = point.removeprefix("back-")
    deep = Deep(rig, BROKEN_LIMITS if to == BROKEN else {})
    deep.begin(to, point)
    acting = deep.reached(point)
    victim = {"updater": deep.updater, "old": deep.old}[who]
    assert acting != victim
    wait_for("the victim to run", lambda: rig.state()[victim]["State"]["Running"])
    before = len(deep.deaths(victim))
    rig.crash(victim)
    wait_for("its death", lambda: len(deep.deaths(victim)) == before + 1)
    deep.go_on()
    deep.ends(result)
