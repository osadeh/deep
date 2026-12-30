"""The machine has no network, as every rig, and the new version isn't there yet."""

from tests.e2e.rig import Rig
from tests.e2e.upgrading import Deep


def test_no_network_no_upgrade(rig: Rig) -> None:
    deep = Deep(rig)
    started = deep.started_at(deep.old)
    deep.begin("v2", "try:before", image="registry.example/deep:9")
    deep.ends("not_started")
    assert deep.started_at(deep.old) == started
    assert deep.read("fault.json"), "nothing should have been tried"
    op = deep.op()
    pull = next(s for s in op["steps"] if s["name"] == "pull")
    assert "registry.example" in op["reason"]
    assert (pull["status"], pull["error"]) == ("failed", op["reason"])
    assert [s["name"] for s in op["steps"]] == ["pull"]
