"""The agent is replaced on real Docker, by good versions and by broken ones."""

import pytest

from tests.e2e.rig import Rig
from tests.e2e.upgrading import VOLUME, Deep


def test_from_version_to_version_with_a_broken_one_between(rig: Rig) -> None:
    deep = Deep(rig)
    deep.begin("v2")
    deep.ends("upgraded")
    second = deep.old
    deep.begin("dies-late")
    deep.ends("rolled_back")
    assert deep.old == second
    deep.begin("v3")
    deep.ends("upgraded")
    assert deep.first not in rig.state(), "only the last one is kept"


@pytest.mark.parametrize(
    ("to", "result", "says"),
    [
        ("no-start", "not_started", "/missing"),
        ("crash", "rolled_back", "ended by itself"),
        ("hang", "rolled_back", "prove"),
        ("cannot-upgrade", "rolled_back", "prove"),
        ("dies-late", "rolled_back", "ended by itself"),
        # These could never be replaced by the next version, or not come back from a broken one.
        ("broken-updater", "rolled_back", "prove"),
        ("broken-restore", "rolled_back", "prove"),
        ("broken-finish", "rolled_back", "prove"),
    ],
)
def test_a_broken_version(rig: Rig, to: str, result: str, says: str) -> None:
    deep = Deep(rig, {"PROVE_WITHIN": 8})
    before = deep.started_at(deep.old)
    deep.begin(to)
    deep.ends(result)
    assert says in deep.op()["reason"]
    assert (deep.started_at(deep.old) == before) == (to == "no-start"), "what is found early must not cost a restart"
    causes = {
        "crash": "crashing",
        "dies-late": "dying late",
        "cannot-upgrade": "this version can't start a container",
        "broken-updater": "import of deep.updater.main halted",
        "broken-restore": "restore is broken in this version",
        "broken-finish": "finish is broken in this version",
    }
    if to in causes:
        assert causes[to] in rig.sh(f"cat {VOLUME}/logs/{deep.new}.log")
