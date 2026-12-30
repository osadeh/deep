"""The one rule for errors in a step: what is another try, what is a pause, what is final, and what ends the process."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from deep.core import limits
from deep.core.clock import Deadline
from deep.core.docker import DockerError, DockerTimeout, DockerUnreachable, NameBusy, NameTaken
from deep.core.files import Damaged
from deep.core.journal import NewerFormat, Operation, State, Status, Step
from deep.core.space import NoRoom
from deep.core.steps import Context, Final, open_context, run_step
from tests.unit.machine import Machine
from tests.unit.replacing import V0, V1, side

LIMITED = {State.PREPARING: 3, State.SWITCHING: 5, State.RESTORING: 5}
TRANSIENT = [
    DockerError(500, "cannot update a stopped container"),
    DockerError(500, "no space left on device"),  # but there is room: the text doesn't decide
    DockerUnreachable("the answer was cut off"),
    DockerTimeout("nothing came"),
    OSError(5, "Input/output error"),
]


class Action:
    """Raises these one after the other, then succeeds. Or goes on raising the last one."""

    def __init__(self, context: Context, *errors: BaseException, forever: bool = False) -> None:
        self.context, self.errors, self.forever = context, list(errors), forever
        self.calls: list[float] = []  # when

    def __call__(self) -> None:
        self.calls.append(self.context.clock.now())
        if self.errors:
            raise self.errors[0] if self.forever and len(self.errors) == 1 else self.errors.pop(0)


class Bench:
    """One step on the pretend machine, without any agent."""

    def __init__(self, machine: Machine) -> None:
        self.machine = machine
        self.context = machine.context(V1)

    def operation(self, state: State = State.PREPARING, tries: int = 0) -> Operation:
        steps = [Step("step", Status.STARTED, tries)] if tries else []
        op = Operation("0002-00000002", side(V0, 0), side(V1, 1), side(V1, 1), state=state, steps=steps)
        self.context.journal.create(op)
        return op

    def run(self, op: Operation, action: Callable[[], None], deadline: Deadline | None = None) -> None:
        self.machine.command(lambda: run_step(self.context, op, "step", action, deadline), seconds=10_000)

    def step(self) -> Step:
        """As it is on the disk."""
        op = self.context.journal.open_operation()
        assert op
        return op.steps[0]

    def docker_is_away(self, seconds: float) -> None:
        """It doesn't answer for so long. Its socket stays the same."""
        engine = self.machine.engine
        engine.up = False
        self.machine.timeline.after(seconds, lambda: setattr(engine, "up", True))


@pytest.fixture
def bench() -> Iterator[Bench]:
    with Machine(idle=True) as machine:
        for name in ("ops", "alive", "proofs", "logs"):
            (machine.state / name).mkdir()
        yield Bench(machine)


def test_the_step_is_journaled_before_it_acts_and_after(bench: Bench) -> None:
    op, seen = bench.operation(), []
    bench.run(op, lambda: seen.append(bench.step()))
    assert seen == [Step("step", Status.STARTED, 1)]
    assert bench.step() == Step("step", Status.DONE, 1)


def test_a_step_that_was_done_acts_again(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context)
    bench.run(op, action)
    bench.run(op, action)
    assert len(action.calls) == 2


# Another try.


@pytest.mark.parametrize("error", TRANSIENT, ids=repr)
def test_an_error_while_docker_answers_and_there_is_room_is_a_failed_try(bench: Bench, error: Exception) -> None:
    op, seen = bench.operation(), []
    fails = Action(bench.context, error)

    def action() -> None:
        seen.append(bench.step())
        fails()

    bench.run(op, action)
    assert [s.tries for s in seen] == [1, 2]
    assert bench.step() == Step("step", Status.DONE, 2)
    assert fails.calls[1] - fails.calls[0] >= limits.RETRY_AFTER


@pytest.mark.parametrize("state", LIMITED)
def test_the_tries_run_out(bench: Bench, state: State) -> None:
    op, action = bench.operation(state), Action(bench.context, DockerError(500, "it is broken"), forever=True)
    with pytest.raises(Final, match="it is broken"):
        bench.run(op, action)
    assert len(action.calls) == LIMITED[state]
    assert bench.step() == Step("step", Status.FAILED, LIMITED[state], "it is broken")


@pytest.mark.parametrize("state", LIMITED)
def test_tries_that_a_crash_ended_count_too(bench: Bench, state: State) -> None:
    op, action = bench.operation(state, tries=LIMITED[state] - 1), Action(bench.context)
    bench.run(op, action)
    assert bench.step().tries == LIMITED[state]
    with pytest.raises(Final):
        bench.run(op, action)
    assert len(action.calls) == 1, "it may not begin once more"
    assert bench.step().status == Status.FAILED


@pytest.mark.parametrize("state", [State.KEPT, State.RESTORED])
def test_cleaning_up_has_no_limit(bench: Bench, state: State) -> None:
    op, action = bench.operation(state), Action(bench.context, *[DockerError(500, "not now")] * 20)
    bench.run(op, action)
    assert bench.step() == Step("step", Status.DONE, 21)


# Final.


@pytest.mark.parametrize("error", [Final("the probe says no"), NameTaken(409, "the probe says no")], ids=repr)
def test_no_more_tries(bench: Bench, error: Exception) -> None:
    op, action = bench.operation(), Action(bench.context, error, forever=True)
    with pytest.raises(Final) as e:
        bench.run(op, action)
    assert "the probe says no" in e.value.reason
    assert len(action.calls) == 1
    assert bench.step() == Step("step", Status.FAILED, 1, "the probe says no")


def test_a_mistake_in_the_code_is_not_a_failed_try(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, KeyError("oops"), forever=True)
    with pytest.raises(KeyError, match="oops"):
        bench.run(op, action)
    assert len(action.calls) == 1


# A name that is busy.


def test_a_busy_name_is_waited_for_within_the_try(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, *[NameBusy(409, "in use")] * limits.BUSY_TRIES)
    bench.run(op, action)
    assert bench.step() == Step("step", Status.DONE, 1)
    gaps = [b - a for a, b in zip(action.calls, action.calls[1:], strict=False)]
    assert min(gaps) >= limits.BUSY_AFTER


def test_a_name_that_stays_busy_is_a_failed_try(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, NameBusy(409, "in use"), forever=True)
    with pytest.raises(Final):
        bench.run(op, action)
    assert len(action.calls) == LIMITED[State.PREPARING] * (1 + limits.BUSY_TRIES)


# A pause: it says nothing about the step.


def test_docker_away_is_a_pause(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, *[DockerUnreachable("down")] * 3)
    deadline = Deadline(bench.context.clock, 100)
    bench.docker_is_away(90)
    bench.run(op, action, deadline)
    assert bench.step().tries <= 3
    assert action.calls[1] - action.calls[0] >= 89, "it acts again only when Docker answers"
    assert deadline.left() > 85, "the time without Docker doesn't count"


def test_a_long_series_of_pauses_costs_no_try(bench: Bench) -> None:
    """Many more than there are tries."""
    op, context = bench.operation(), bench.context
    calls = 0

    def action() -> None:
        nonlocal calls
        calls += 1
        if calls <= 10:
            bench.docker_is_away(20)
            context.docker.version()

    bench.run(op, action)
    assert calls == 11
    assert bench.step() == Step("step", Status.DONE, 1)


def test_after_two_minutes_without_docker_it_ends_for_a_fresh_socket(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, DockerUnreachable("down"), forever=True)
    bench.docker_is_away(9999)
    with pytest.raises(SystemExit) as e:
        bench.run(op, action)
    assert e.value.code == limits.EXIT_FOR_RESTART
    assert 0 <= bench.machine.timeline.now - action.calls[0] - limits.PAUSE_LONGEST < 15


def test_an_end_for_a_fresh_socket_costs_no_try(bench: Bench) -> None:
    """Neither of this step, nor of those before it, which every life begins again. Only what failed counts."""
    op, context, engine = bench.operation(State.SWITCHING), bench.context, bench.machine.engine
    good = Action(context)
    for life in range(2 * limits.TRIES_SWITCHING):
        first = [DockerError(500, "not now")] if life == 0 else []
        silent = Action(context, *first, DockerUnreachable("down"), forever=True)

        def act(silent: Action = silent) -> None:
            engine.up = len(silent.errors) > 1
            silent()

        def live(act: Callable[[], None] = act) -> None:
            run_step(context, op, "before", good)
            run_step(context, op, "step", act)

        with pytest.raises(SystemExit):
            bench.machine.command(live, seconds=10_000)
        engine.up = True
        assert (op.tries("before"), op.tries("step")) == (0, 1)
    assert context.journal.open_operation() == op, "and that is on the disk"
    bench.run(op, good)


def test_any_other_end_costs_a_try(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, SystemExit(0))
    with pytest.raises(SystemExit):
        bench.run(op, action)
    assert bench.step() == Step("step", Status.STARTED, 1)


def test_the_tries_of_the_way_back_are_spread(bench: Bench) -> None:
    """What disturbs it may pass, and nobody else is there."""
    op, action = bench.operation(State.RESTORING), Action(bench.context, DockerError(500, "busy"), forever=True)
    with pytest.raises(Final):
        bench.run(op, action)
    gaps = [round(b - a) for a, b in zip(action.calls, action.calls[1:], strict=False)]
    assert gaps == [2, 5, 15, 30]
    assert bench.machine.timeline.now - action.calls[-1] < 1, "after the last one there is nothing to wait for"


def test_it_does_not_end_without_room_because_docker_could_not_restart_it(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context, DockerUnreachable("down"))
    bench.machine.disk.fill(leave=limits.START_ROOM - 4096)
    bench.docker_is_away(1000)
    bench.run(op, action)
    assert action.calls[1] - action.calls[0] >= 999
    assert bench.step() == Step("step", Status.DONE, 1)


@pytest.mark.parametrize("error", [DockerError(500, "strange"), OSError(5, "strange"), NoRoom("full")], ids=repr)
def test_any_error_without_room_is_a_pause_until_there_is_room(bench: Bench, error: Exception) -> None:
    op, action = bench.operation(), Action(bench.context, *[error] * 10)
    deadline = Deadline(bench.context.clock, 100)
    disk = bench.machine.disk

    def full() -> None:
        disk.fill()
        bench.machine.timeline.after(500, disk.empty)

    def act() -> None:
        if action.errors:
            full()
        action()

    bench.run(op, act, deadline)
    assert bench.step() == Step("step", Status.DONE, 1)
    assert min(b - a for a, b in zip(action.calls, action.calls[1:], strict=False)) >= 499
    assert deadline.left() > 50, "the time without room doesn't count"


def test_nothing_is_done_before_it_is_in_the_journal(bench: Bench) -> None:
    op, action = bench.operation(), Action(bench.context)
    bench.machine.disk.fill()
    bench.machine.timeline.after(300, bench.machine.disk.empty)
    begun = bench.machine.timeline.now
    bench.run(op, action)
    assert action.calls[0] - begun >= 300
    assert bench.step() == Step("step", Status.DONE, 1)


# What they work with.


def test_the_context_of_a_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "ops").mkdir()
    (tmp_path / "install.json").write_text('{"format": 1, "install": "mine"}')
    monkeypatch.setenv("DEEP_CONTAINER", V1)
    context = open_context(tmp_path, "/nowhere.sock")
    assert (context.container, context.install, context.state) == (V1, "mine", tmp_path)
    assert context.space.folder == tmp_path
    assert context.journal.open_operation() is None
    with pytest.raises(DockerUnreachable, match=r"/nowhere\.sock"):
        context.docker.version()


@pytest.mark.parametrize(
    ("text", "error"),
    [(None, FileNotFoundError), ("", Damaged), (json.dumps({"format": 2, "install": "mine"}), NewerFormat)],
)
def test_no_context_without_a_good_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None, error: type[Exception]
) -> None:
    monkeypatch.setenv("DEEP_CONTAINER", V1)
    if text is not None:
        (tmp_path / "install.json").write_text(text)
    with pytest.raises(error):
        open_context(tmp_path, "/nowhere.sock")


def test_no_context_without_a_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "install.json").write_text('{"format": 1, "install": "mine"}')
    monkeypatch.delenv("DEEP_CONTAINER", raising=False)
    with pytest.raises(KeyError):
        open_context(tmp_path, "/nowhere.sock")
