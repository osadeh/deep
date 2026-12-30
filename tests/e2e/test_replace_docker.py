"""Docker is restarted, or the machine is shut down in good order, in the middle of an upgrade."""

import pytest

from tests.e2e.rig import ENGINE, Rig
from tests.e2e.upgrading import ALL, VOLUME, Deep


@pytest.mark.parametrize(
    ("to", "point", "results"),
    [
        ("v2", "try:before", ["upgraded", "not_started"]),
        # A new agent on trial can't get a fresh socket, so a good version may be turned down. That is safe.
        ("v2", "rehearsal:before", ["upgraded", "rolled_back"]),
        ("v2", "rehearsal:after", ["upgraded"]),
        ("cannot-upgrade", "check-old:0", ["rolled_back"]),
    ],
)
def test_docker_is_restarted_with_live_restore(rig: Rig, to: str, point: str, results: list[str]) -> None:
    """All go on running, with a dead socket."""
    deep = Deep(rig, {"PROVE_WITHIN": 12})
    deep.begin(to, point)
    who = deep.reached(point)
    before = rig.state()[who]["State"]
    rig.restart_docker(live_restore=True)
    after = rig.state()[who]["State"]
    assert (after["Pid"], after["Running"]) == (before["Pid"], True), "it should have kept running"
    deep.go_on()
    result = deep.ends(*results)  # which also asks whether the winner reaches Docker
    print(f"Docker {ENGINE}, restarted at {point}: {result}")


@pytest.mark.parametrize(
    ("what", "late"), [("machine", 3), ("docker", 0), *([("machine", 0), ("docker", 3)] if ALL else [])]
)
def test_all_are_told_to_stop_during_a_trial(rig: Rig, what: str, late: int) -> None:
    """The updater must not take the end of the new agent for a failure, also if it is told a little later itself."""
    deep = Deep(rig, {"PROVE_STEADY": 8})
    if late:
        rig.sh(f"echo {late} > {VOLUME}/ends-late")
    deep.begin("v2", "rehearsal:after")
    assert deep.reached("rehearsal:after") == deep.new
    deep.go_on()
    op = deep.op()
    assert (op["state"], [s["status"] for s in op["steps"] if s["name"] == "prove"]) == ("switching", ["started"])
    trial = deep.started_at(deep.new)
    if what == "machine":
        rig.reboot(hard=False)
    else:
        rig.restart_docker()
    assert deep.op()["state"] == "switching", "the trial was over before Docker stopped"
    try:
        deep.ends("upgraded", rebooted=True)
    finally:
        print(f"Docker {ENGINE}, {what}, {late} s late: {deep.op()['result']}, {deep.op()['reason']}")
    assert deep.started_at(deep.old) > trial, "it was the new agent's second trial"
