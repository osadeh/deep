"""Too little room for an upgrade, and a disk that fills up in the middle of one."""

import time

import pytest

from tests.e2e.rig import BALLAST, ENGINE, Rig, wait_for
from tests.e2e.upgrading import RESERVE, Deep

MB = 1 << 20
NO_SPACE = "no space left on device"


def test_too_little_room_is_refused_before_anything_happens(rig: Rig) -> None:
    deep = Deep(rig)
    started = deep.started_at(deep.old)
    rig.fill_disk(leave=500 * MB)
    deep.begin("v2", "try:before")
    deep.ends("not_started")
    assert "512 MB are needed" in deep.op()["reason"]
    assert deep.started_at(deep.old) == started
    assert deep.read("fault.json"), "it should have been refused before that"


def test_the_disk_fills_while_a_broken_version_is_on_trial(rig: Rig) -> None:
    """The reserve is all that is left for the way back, and it is enough."""
    deep = Deep(rig, {"PROVE_WITHIN": 8})
    deep.begin("cannot-upgrade", "prove:0")
    deep.reached("prove:0")
    deep.fill_all_but_the_reserve()
    wait_for("the release of the reserve", lambda: deep.look().reserve == 0)
    assert rig.free_disk() <= RESERVE + MB
    deep.go_on()
    deep.ends("rolled_back", reserve=False)
    assert rig.free_disk() <= RESERVE + MB, "somebody made room, so this proves nothing"


def test_a_full_disk_and_a_crash_of_the_updater(rig: Rig) -> None:
    """From Docker 28 on, Docker gives up on it. The new agent has to bring it back, once there is room."""
    deep = Deep(rig)
    deep.begin("v2", "prove:0")
    assert deep.reached("prove:0") == deep.updater
    wait_for("the new agent", lambda: deep.new in deep.look().alive)
    deep.fill_completely()
    rig.crash(deep.updater)
    if ENGINE == "25":
        wait_for("its restart", lambda: rig.state()[deep.updater]["State"]["Running"])
    else:
        seen = []
        for _ in range(10):  # Docker doesn't try again, and the new agent can't start it either
            time.sleep(0.5)
            state = rig.state()[deep.updater]["State"]
            seen.append(f"{state['Status']} {state['Error']}")
        print("\n".join(seen))
        assert not any(s.startswith("running") for s in seen[2:]), deep.story()
        assert any(NO_SPACE in s for s in seen), deep.story()
    assert rig.free_disk() < MB
    assert rig.state()[deep.new]["State"]["Running"]
    deep.make_room()
    deep.ends("upgraded")


@pytest.mark.parametrize(
    ("to", "point", "keeps"), [("v2", "retire-old:0", "old"), ("cannot-upgrade", "stop-new:0", "new")]
)
@pytest.mark.parametrize("leave", [0, 4 * MB])
def test_nobody_is_stopped_on_a_full_disk(rig: Rig, to: str, point: str, keeps: str, leave: int) -> None:
    """Because nobody else could be started. It isn't counted as a failure, so it goes on when there is room.

    With 4 MB the journal can still be written, so a try that is wrongly counted shows. Without any it
    would wait too.
    """
    deep = Deep(rig, {"PROVE_WITHIN": 8} if to == "cannot-upgrade" else {})
    deep.begin(to, point)
    deep.reached(point)
    keeper = {"old": deep.old, "new": deep.new}[keeps]
    started = deep.started_at(keeper)
    deep.fill_completely()
    if leave:
        rig.sh(f"truncate -s $(($(stat -c %s {BALLAST}) - {leave})) {BALLAST}; sync")
    deep.go_on()
    time.sleep(5)  # long enough for all tries, if they counted
    assert rig.free_disk() < leave + MB
    found = rig.state()[keeper]["State"]
    assert found["Running"] and found["StartedAt"] == started
    assert deep.op()["state"] == ("switching" if to == "v2" else "restoring")
    deep.make_room()
    deep.ends("upgraded" if to == "v2" else "rolled_back")
