"""The journal is all that a restarted agent or updater knows, so it is exact or it isn't used."""

import json
import re
from collections.abc import Callable
from copy import deepcopy
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from deep.core import limits
from deep.core.files import Damaged
from deep.core.journal import (
    NEXT,
    Forbidden,
    Journal,
    NewerFormat,
    Operation,
    OperationOpen,
    Result,
    Side,
    State,
    Status,
    Step,
    side_from_json,
    side_to_json,
)
from deep.core.space import NoRoom, Space
from deep.core.spec import AGENT, UPDATER

WAY = {  # one way to reach each state
    State.REQUESTED: [],
    State.PREPARING: [State.PREPARING],
    State.SWITCHING: [State.PREPARING, State.SWITCHING],
    State.KEPT: [State.PREPARING, State.SWITCHING, State.KEPT],
    State.RESTORING: [State.PREPARING, State.SWITCHING, State.RESTORING],
    State.RESTORED: [State.PREPARING, State.SWITCHING, State.RESTORING, State.RESTORED],
    State.ATTENTION: [State.PREPARING, State.SWITCHING, State.RESTORING, State.ATTENTION],
    State.DONE: [State.PREPARING, State.DONE],
}


@pytest.fixture
def journal(tmp_path: Path) -> Journal:
    (tmp_path / "ops").mkdir()
    return Journal(tmp_path, Space(tmp_path))


def operation(journal: Journal, state: State = State.REQUESTED) -> Operation:
    op_id = journal.new_id()
    op = Operation(
        id=op_id,
        old=Side("deep-agent-0000-00000000", "sha256:one", "1.0.0", AGENT.to_json()),
        new=Side(f"deep-agent-{op_id}", "deep:2", "2.0.0", AGENT.to_json()),
        updater=Side(f"deep-updater-{op_id}", "sha256:one", "1.0.0", UPDATER.to_json()),
    )
    journal.create(op)
    for step in WAY[state]:
        journal.set_state(op, step)
    return op


def file(tmp_path: Path) -> Path:
    [path] = (tmp_path / "ops").iterdir()
    return path


def change(path: Path, edit: Callable[[Any], object]) -> None:
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))


def test_nothing_is_open_at_first(journal: Journal) -> None:
    assert journal.open_operation() is None


def test_every_change_is_on_the_disk(journal: Journal, tmp_path: Path) -> None:
    op = operation(journal)
    changes: list[Callable[[], None]] = [
        lambda: None,
        lambda: journal.set_state(op, State.PREPARING),
        lambda: journal.begin(op, "pull"),
        lambda: journal.fail(op, "pull", "no network"),
        lambda: journal.begin(op, "pull"),
        lambda: journal.set_new_image(op, "sha256:two"),
        lambda: journal.finish(op, "pull"),
        lambda: journal.set_reason(op, "the probe said no"),
    ]
    for make in changes:
        make()
        assert Journal(tmp_path, Space(tmp_path)).open_operation() == op
    assert op.new.image == "sha256:two"
    assert op.reason == "the probe said no"
    assert json.loads(file(tmp_path).read_text())["format"] == 1


@pytest.mark.parametrize(("before", "after"), list(product(State, State)))
def test_only_the_drawn_transitions(journal: Journal, before: State, after: State) -> None:
    op = operation(journal, before)
    unchanged = deepcopy(op)
    if after in NEXT[before]:
        journal.set_state(op, after)
        assert op.state == after
    else:
        with pytest.raises(Forbidden):
            journal.set_state(op, after)
        assert op == unchanged
        assert journal.open_operation() == (None if before == State.DONE else unchanged)


def test_the_table_is_the_plan() -> None:
    allowed = {f"{a} {b}" for a, following in NEXT.items() for b in following}
    assert allowed == {
        "requested preparing", "preparing switching", "preparing done", "switching kept", "switching restoring",
        "kept done", "restoring restored", "restoring attention", "restored done", "attention restoring",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("before", "result"),
    [
        (State.PREPARING, Result.NOT_STARTED),
        (State.KEPT, Result.UPGRADED),
        (State.RESTORED, Result.ROLLED_BACK),
    ],
)
def test_the_result_follows_from_the_way(journal: Journal, tmp_path: Path, before: State, result: Result) -> None:
    op = operation(journal, before)
    journal.set_state(op, State.DONE)
    assert op.result == result
    assert json.loads(file(tmp_path).read_text())["result"] == result
    assert journal.open_operation() is None


def test_a_reason_stays_until_there_is_another(journal: Journal) -> None:
    op = operation(journal, State.SWITCHING)
    journal.set_state(op, State.RESTORING, "no proof")
    journal.set_state(op, State.RESTORED)
    assert op.reason == "no proof"


# Steps.


def test_every_beginning_counts_even_of_a_step_that_was_done(journal: Journal) -> None:
    op = operation(journal, State.SWITCHING)
    journal.begin(op, "retire-old")
    assert op.steps == [Step("retire-old", Status.STARTED, 1)]
    journal.finish(op, "retire-old")
    assert op.steps == [Step("retire-old", Status.DONE, 1)]
    journal.begin(op, "retire-old")
    journal.begin(op, "start-new")
    journal.fail(op, "start-new", "it is busy")
    assert [(s.name, s.status, s.tries, s.error) for s in op.steps] == [
        ("retire-old", "started", 2, None),
        ("start-new", "failed", 1, "it is busy"),
    ]
    assert (op.tries("retire-old"), op.tries("prove")) == (2, 0)


def test_a_new_state_has_all_its_tries(journal: Journal) -> None:
    """Otherwise an updater that starts again in `attention` would give up without trying."""
    op = operation(journal, State.RESTORING)
    journal.begin(op, "start-old")
    journal.fail(op, "start-old", "it is busy")
    journal.set_state(op, State.ATTENTION)
    assert op.steps[0].error == "it is busy"
    journal.set_state(op, State.RESTORING)
    assert op.tries("start-old") == 0


def test_a_step_that_never_began_cannot_end(journal: Journal) -> None:
    op = operation(journal, State.PREPARING)
    with pytest.raises(ValueError, match="never began"):
        journal.finish(op, "pull")


# Refusing to guess.


def test_a_newer_format(journal: Journal, tmp_path: Path) -> None:
    operation(journal)
    file(tmp_path).write_text('{"format": 2, "phase": "something new"}')
    with pytest.raises(NewerFormat):
        journal.open_operation()
    with pytest.raises(NewerFormat):
        journal.create(deepcopy(operation_like(journal)))


def test_an_unknown_kind_is_a_newer_one(journal: Journal, tmp_path: Path) -> None:
    """Even if the rest looks like one that this version knows."""
    operation(journal)
    data = json.loads(file(tmp_path).read_text())
    file(tmp_path).write_text(json.dumps({**data, "kind": "server-upgrade"}))
    with pytest.raises(NewerFormat, match="server-upgrade"):
        journal.open_operation()


def test_a_finished_one_of_an_unknown_kind_stops_nobody(journal: Journal, tmp_path: Path) -> None:
    """A later version did it, and was then replaced by this one again."""
    text = '{"format": 1, "id": "0007-00000007", "kind": "server-upgrade", "state": "done", "database": 5}'
    (tmp_path / "ops/0007-00000007.json").write_text(text)
    assert journal.open_operation() is None
    ids = [operation(journal, State.DONE).id for _ in range(limits.OPERATIONS_KEPT - 1)]
    assert ids[0].startswith("0008-")
    assert (tmp_path / "ops/0007-00000007.json").read_text() == text
    operation(journal, State.DONE)
    assert not (tmp_path / "ops/0007-00000007.json").exists(), "it is pruned like all others"


def test_a_finished_one_with_a_newer_format_is_not_understood(journal: Journal, tmp_path: Path) -> None:
    """`done` may mean something else there."""
    operation(journal, State.DONE)
    change(file(tmp_path), lambda data: data.update(format=2))
    with pytest.raises(NewerFormat):
        journal.open_operation()


def operation_like(journal: Journal) -> Operation:
    side = Side("a", "b", "c", {})
    return Operation(journal.new_id(), side, side, side)


def test_unknown_fields_are_kept(journal: Journal, tmp_path: Path) -> None:
    op = operation(journal, State.PREPARING)
    journal.begin(op, "pull")
    unknown = [1, {"a": None}]

    def parts(data: Any) -> list[Any]:
        return [data, data["old"], data["new"], data["updater"], data["steps"][0], data["new"]["spec"]]

    change(file(tmp_path), lambda data: [part.update(unknown=unknown) for part in parts(data)])
    read = journal.open_operation()
    assert read
    journal.finish(read, "pull")
    journal.set_new_image(read, "sha256:two")
    journal.set_state(read, State.SWITCHING)
    data = json.loads(file(tmp_path).read_text())
    assert data["state"] == "switching"
    assert [part["unknown"] for part in parts(data)] == [unknown] * 6


@pytest.mark.parametrize(
    "edit",
    [
        lambda d: d.pop("format"),
        lambda d: d.update(format="1"),
        lambda d: d.update(format=0),
        lambda d: d.update(format=True),
        lambda d: d.pop("state"),
        lambda d: d.update(state="switched"),
        lambda d: d.update(id="0009-00000000"),
        lambda d: d.pop("old"),
        lambda d: d.update(new="deep:2"),
        lambda d: d["updater"].pop("image"),
        lambda d: d["new"].update(spec=None),
        lambda d: d.update(steps={}),
        lambda d: d.update(steps=[{"name": "pull", "status": "begun", "tries": 1, "error": None}]),
        lambda d: d.update(steps=[{"name": "pull", "status": "done", "tries": "1", "error": None}]),
        lambda d: d.update(result="fine"),
        lambda d: d.pop("reason"),
        lambda d: d.update(reason=5),
    ],
)
def test_a_file_that_makes_no_sense(journal: Journal, tmp_path: Path, edit: Callable[[Any], object]) -> None:
    operation(journal)
    change(file(tmp_path), edit)
    with pytest.raises(Damaged, match="is damaged"):
        journal.open_operation()


def test_a_file_that_was_cut_off(journal: Journal, tmp_path: Path) -> None:
    operation(journal)
    path = file(tmp_path)
    path.write_bytes(path.read_bytes()[:-20])
    with pytest.raises(Damaged):
        journal.open_operation()


def test_no_folder_is_not_the_same_as_no_operation(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        Journal(tmp_path, Space(tmp_path)).open_operation()


@pytest.mark.parametrize("call", ["begin", "finish", "fail", "set_state", "set_reason", "set_new_image"])
def test_what_could_not_be_written_did_not_happen(journal: Journal, monkeypatch: pytest.MonkeyPatch, call: str) -> None:
    op = operation(journal, State.PREPARING)
    journal.begin(op, "pull")
    before = deepcopy(op)
    calls: dict[str, Callable[[], None]] = {
        "begin": lambda: journal.begin(op, "pull"),
        "finish": lambda: journal.finish(op, "pull"),
        "fail": lambda: journal.fail(op, "pull", "no"),
        "set_state": lambda: journal.set_state(op, State.SWITCHING),
        "set_reason": lambda: journal.set_reason(op, "no"),
        "set_new_image": lambda: journal.set_new_image(op, "sha256:two"),
    }

    def full(*_: object) -> None:
        raise NoRoom("full")

    with monkeypatch.context() as patch:
        patch.setattr("deep.core.journal.write_atomic", full)
        with pytest.raises(NoRoom):
            calls[call]()
    assert op == before
    assert journal.open_operation() == before
    calls[call]()
    assert op != before


# One after the other.


def test_ids_count_up_and_have_no_clock(journal: Journal) -> None:
    ids = []
    for _ in range(3):
        op = operation(journal, State.DONE)
        ids.append(op.id)
    assert [i.split("-")[0] for i in ids] == ["0001", "0002", "0003"]
    assert all(re.fullmatch(r"\d{4}-[0-9a-f]{8}", i) for i in ids)


def test_ids_after_9999(journal: Journal, tmp_path: Path) -> None:
    first = operation(journal, State.DONE)
    data = json.loads(file(tmp_path).read_text())
    file(tmp_path).unlink()
    for op_id in ("9999-00000000", "10000-00000000"):
        (tmp_path / f"ops/{op_id}.json").write_text(json.dumps({**data, "id": op_id}))
    assert first.id != journal.new_id()
    assert journal.new_id().startswith("10001-")


@pytest.mark.parametrize("state", [s for s in State if s != State.DONE])
def test_only_one_is_open(journal: Journal, state: State) -> None:
    op = operation(journal, state)
    with pytest.raises(OperationOpen, match=op.id):
        journal.create(operation_like(journal))
    assert journal.open_operation() == op


def test_the_last_20_finished_ones_are_kept(journal: Journal, tmp_path: Path) -> None:
    (tmp_path / "ops/notes.txt").touch()
    ids = [operation(journal, State.DONE).id for _ in range(limits.OPERATIONS_KEPT + 3)]
    opened = operation(journal)
    left = sorted(p.stem for p in (tmp_path / "ops").glob("*.json"))
    assert left == [*ids[3:], opened.id]
    assert (tmp_path / "ops/notes.txt").exists()


def test_a_damaged_old_one_stops_nobody(journal: Journal, tmp_path: Path) -> None:
    old = operation(journal, State.DONE)
    new = operation(journal)
    (tmp_path / f"ops/{old.id}.json").write_text("")
    assert journal.open_operation() == new


def test_a_side_alone() -> None:
    side = Side("a", "b", "c", {"command": ["agent"]}, extra={"new": 1})
    assert side_from_json(json.loads(json.dumps(side_to_json(side)))) == side
