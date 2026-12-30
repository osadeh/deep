"""The agent is replaced on the pretend machine, and something goes wrong at every single point on the way.

What must be true at the end is in replacing.look(), and what must be true at every moment in Machine._allowed().

`make test` tries most faults at every point, and some of the pairs. This tries all pairs too, and more versions,
engines and orders. It takes many minutes:

    make test-sim
"""

import functools
import multiprocessing
import os
import random
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import ProcessPoolExecutor
from typing import Any, NamedTuple
from unittest.mock import patch

import pytest

from deep.core import limits
from deep.core.docker import DockerTimeout, Json
from deep.core.journal import Result
from tests.unit.machine import BROKEN, ON_REQUESTS, WORKS_ONCE, Fault, Machine
from tests.unit.replacing import (
    FOREIGN,
    LONG,
    NEW,
    NOTHING,
    OLD,
    V1,
    Course,
    Played,
    Scenario,
    begin,
    foreign,
    install,
    latest,
    play,
)

ALL = os.environ.get("DEEP_SIM") == "all"
ANY = NEW | OLD | NOTHING
PAIRS = 30  # of each kind, if not ALL


class Case(NamedTuple):
    scenario: Scenario
    allowed: Collection[Result]


def attempt(case: Case) -> str | NotImplementedError:
    """What is wrong, or nothing."""
    try:
        play(case.scenario, case.allowed)
    except AssertionError as e:
        return str(e)
    except NotImplementedError as e:
        return e
    return ""


@functools.cache
def workers() -> ProcessPoolExecutor:
    """More than 5 only wait for each other, for the file system."""
    return ProcessPoolExecutor(min(5, os.cpu_count() or 1), multiprocessing.get_context("spawn"))


def in_parallel[A, B](do: Callable[[A], B], what: list[A]) -> list[B]:
    """Unless the tests themselves already run in parallel."""
    if "PYTEST_XDIST_WORKER" in os.environ:
        return [do(one) for one in what]
    return list(workers().map(do, what, chunksize=4))


def try_all(cases: Iterable[Case]) -> None:
    cases = list(cases)
    assert cases
    found = in_parallel(attempt, cases)
    for result in found:
        if isinstance(result, NotImplementedError):
            raise result
    failed = [f"{case.scenario}" for case, result in zip(cases, found, strict=True) if result]
    if failed:
        first = next(result for result in found if result)
        raise AssertionError(f"{len(failed)} of {len(cases)} fail: {', '.join(failed[:20])}\n\nThe first: {first}")


def points(plain: Played, what: str) -> range:
    return range(1, 1 + len(plain.requests if what in ON_REQUESTS else plain.changes))


def allowed(what: str, to: str, after_hand_over: bool) -> set[Result]:
    """How it may end after this fault. A crash of the new agent on trial may always end it; play() sees to that."""
    best = NEW if to not in BROKEN else NOTHING if to in ("no-start", "no-probe") else OLD
    match what.partition("-")[0]:
        case "kill" | "others" | "reboot" | "lose" | "cut" | "fail":
            return best  # nothing has happened that a good version would have to pay for
        case "full" if after_hand_over:
            return best  # the reserve is enough
        case "full":
            return best | NOTHING
    return best | OLD | NOTHING


# Without any fault.


def test_an_upgrade() -> None:
    played = play(Scenario())
    assert played.starts == {"old": 0, "new": 1}
    assert played.reason == ""


def test_the_same_scenario_is_the_same_run() -> None:
    """Otherwise a failure could not be played again."""
    scenario = Scenario.parse("to=v2 engine=29 seed=5 kill@17 reboot@50")
    assert Scenario.parse(str(scenario)) == scenario
    assert play(scenario).log == play(scenario).log


@pytest.mark.parametrize("to", BROKEN)
def test_a_broken_version(to: str) -> None:
    early = to in ("no-start", "no-probe")
    played = play(Scenario(to), NOTHING if early else OLD)
    assert played.starts["old"] == (0 if early else 1), "what the probe finds must not cost a restart"
    assert played.reason, "the user has to be told why"


def test_two_upgrades_in_a_row() -> None:
    with Machine(thorough=True) as machine:
        install(machine)
        machine.run(5)
        names = []
        for to in ("v2", "v3"):
            names.append(begin(machine, to))
            assert machine.run(LONG, Course(machine).done), machine.tail()
            assert latest(machine)["result"] == "upgraded", machine.tail()
            machine.run(1)
        left = {n: f"{c.image.version} {c.status} {c.policy}" for n, c in machine.containers.items()}
        left = {n: text for n, text in left.items() if n not in FOREIGN}
        assert left == {names[1]: "3.0.0 running always", names[0]: "2.0.0 exited no"}, machine.tail()
        assert not machine.wrong
        assert foreign(machine) == []


def test_an_upgrade_after_one_that_was_rolled_back() -> None:
    with Machine() as machine:
        install(machine)
        machine.run(5)
        for to, result in (("crash", "rolled_back"), ("no-probe", "not_started"), ("v2", "upgraded")):
            new = begin(machine, to)
            assert machine.run(LONG, Course(machine).done), machine.tail()
            assert latest(machine)["result"] == result, machine.tail()
            machine.run(1)
        assert {n for n, c in machine.containers.items() if c.on and n.startswith("deep-agent-000")} == {
            new, "deep-agent-0009-ffffffff",
        }  # fmt: skip
        assert not machine.wrong


# The download, and room on the disk.


def test_an_image_that_has_to_be_downloaded() -> None:
    play(Scenario(download=True))


@pytest.mark.parametrize(
    ("trouble", "tries", "says"),
    [("offline", 3, "no such host"), ("not in the registry", 1, "not found"), ("no room", 1, "MB")],
)
def test_no_image_no_upgrade(trouble: str, tries: int, says: str) -> None:
    with Machine() as machine:
        install(machine)
        image = machine.engine.images.pop("deep:v2")
        if trouble != "not in the registry":
            machine.engine.registry["deep:v2"] = image
        machine.engine.online = trouble != "offline"
        if trouble == "no room":
            machine.disk.fill(leave=1000 << 20)  # the margin and the download need 1 GB
        machine.run(5)
        starts = machine.containers[V1].starts
        begin(machine, "v2")
        assert machine.run(LONG, Course(machine).done), machine.tail()
        op = latest(machine)
        assert op["result"] == "not_started", machine.tail()
        assert says in op["reason"]
        assert machine.containers[V1].starts == starts
        assert [r for r in machine.requests if "images/create" in r] == [
            f"{V1}: POST images/create"
        ] * (0 if trouble == "no room" else tries)  # fmt: skip
        assert not [c for c in machine.changes if "create" in c], "nothing has been made"


def test_the_disk_fills_during_the_download() -> None:
    with Machine() as machine:
        install(machine)
        image = machine.engine.images.pop("deep:v2")
        machine.engine.registry["deep:v2"] = type(image)(image.id, size=2 << 30, version=image.version)
        machine.disk.fill(leave=1500 << 20)
        machine.run(5)
        begin(machine, "v2")
        assert machine.run(LONG, Course(machine).done), machine.tail()
        assert latest(machine)["result"] == "not_started", machine.tail()
        assert machine.containers[V1].status == "running"


# One fault, at every point.

# With 5, for example, `make test` tries only every fifth point: where that is slow, or much like another fault.
FAULTS = {
    "kill": 1, "reboot": 1, "lose": 1, "others": 3, "fail": 3, "socket": 3, "prune": 3, "full": 4, "fuller": 4,
    "hide-old": 5, "hide-new": 5, "hide-updater": 5, "lie-old": 5, "lie-new": 5, "lie-updater": 5,
    **({"cut": 1, "down": 1} if ALL else {}),
}  # fmt: skip


@pytest.mark.parametrize("to", ["v2", "crash", *(b for b in BROKEN if b != "crash" and ALL)])
@pytest.mark.parametrize("what", FAULTS)
def test_one_fault(what: str, to: str) -> None:
    cases = []
    for engine, seed in [("28", 0), ("25", 1), ("28", 2), ("29", 3)] if ALL else [("28", 0)]:
        start = Scenario(to, engine, seed)
        plain = play(start, ANY)
        for at in points(plain, what)[:: 1 if ALL else FAULTS[what]]:
            if not ALL and to != "v2" and what not in ON_REQUESTS and at < plain.handed_over:
                continue  # until then all versions are the same
            late = bool(plain.handed_over) and what not in ON_REQUESTS and at > plain.handed_over
            cases.append(Case(start.with_faults(Fault(what, at)), allowed(what, to, late)))
    try_all(cases)


@pytest.mark.parametrize("to", ["v2", "crash"])
def test_another_order_of_what_happens_at_the_same_time(to: str) -> None:
    """With each seed, agent and updater give way to each other at other moments."""
    try_all(Case(Scenario(to, seed=seed), NEW if to == "v2" else OLD) for seed in range(1, 1000 if ALL else 40))


@pytest.mark.parametrize("engine", ["25", "28", "29"] if ALL else ["28"])
@pytest.mark.parametrize("to", ["v2", "cannot-upgrade"])
def test_a_full_disk_and_a_crash_while_two_run(to: str, engine: str) -> None:
    """From Docker 28 on, only the other one brings back what crashed. The disk stays completely full for a while.

    The broken version has to be one that goes on running. If it ends too, nobody is left; that limit is known.
    """
    start = Scenario(to, engine)
    plain = play(start, ANY)
    together = [at for at in points(plain, "kill") if at >= plain.handed_over and plain.company[at - 1] == 2]
    assert len(together) > 10
    if not ALL:
        together = together[:: 1 + len(together) // 20]
    try_all(
        Case(start.with_faults(Fault("fuller", at), Fault(who, at)), NEW | OLD if to == "v2" else OLD)
        for at in together
        for who in ("kill", "others")
    )


def test_a_full_disk_and_a_crash_of_the_old_agent_before_the_hand_over() -> None:
    """The updater already runs, but idle. Nobody else can bring the old agent back."""
    start = Scenario()
    plain = play(start)
    both = [at for at in points(plain, "others") if at <= plain.handed_over and plain.company[at - 1] == 2]
    by_updater = [at for at in both if plain.changes[at - 1].startswith("deep-updater")]
    assert by_updater
    try_all(Case(start.with_faults(Fault("fuller", at), Fault("others", at)), ANY) for at in by_updater)


@pytest.mark.parametrize("to", ["v2", "cannot-upgrade"])
def test_someone_deletes_the_updater_while_an_agent_runs(to: str) -> None:
    start = Scenario(to)
    plain = play(start, ANY)
    together = [at for at in points(plain, "delete") if at >= plain.handed_over and plain.company[at - 1] == 2]
    if not ALL:
        together = together[:: 1 + len(together) // 20]
    try_all(Case(start.with_faults(Fault("delete-updater", at)), ANY) for at in together)


@pytest.mark.parametrize(
    ("to", "what", "after"),
    [
        # The old agent is hidden while it still has `always`, so it comes back when Docker finds it again.
        ("v2", "hide-old", None),
        # With a dead socket the updater never gets ready, and giving up needs Docker too.
        ("v2", "socket", "deep-updater-0002-00000002/start"),
        # The old agent is back, but can't prove itself with a dead socket.
        ("crash", "socket", f"{V1}/start"),
        # Nor on a full disk, for longer than it may take.
        ("crash", "fuller", f"{V1}/start"),
    ],
)
def test_traps_found_while_writing_this(to: str, what: str, after: str | None) -> None:
    """test_one_fault finds them too, but `make test` leaves some of its points out. These are the next few, too."""
    start = Scenario(to)
    plain = play(start, ANY)
    at = next(i for i, change in enumerate(plain.changes, 1) if after in change) if after else plain.handed_over
    try_all(
        Case(start.with_faults(Fault(what, n)), allowed(what, to, n > plain.handed_over)) for n in range(at, at + 6)
    )


def test_the_proof_from_before_a_reboot_does_not_count() -> None:
    start = Scenario(WORKS_ONCE)
    at = next(i for i, change in enumerate(play(start).changes, 1) if "rename proofs/deep-agent-0002" in change)
    play(start.with_faults(Fault("reboot", at)), OLD)


@pytest.mark.parametrize("change", ["deep-agent-0002-00000002/start", "deep-agent-0002-00000002: mkdir"])
def test_a_good_version_does_not_pay_for_a_full_disk(change: str) -> None:
    """It can't write its proof for longer than it may take, but the time without room doesn't count."""
    start = Scenario()
    at = next(i for i, text in enumerate(play(start).changes, 1) if change in text)
    play(start.with_faults(Fault("fuller", at)))


def test_a_good_version_does_not_pay_for_a_silent_docker() -> None:
    with Machine() as machine, patch.object(limits, "PROVE_WITHIN", 60):
        install(machine)
        machine.run(5)
        new = begin(machine, "v2")
        assert machine.run(LONG, lambda: new in machine.containers and machine.containers[new].on), machine.tail()
        machine.engine.up = False
        machine.run(100)
        machine.engine.up = True
        assert machine.run(LONG, Course(machine).done), machine.tail()
        assert latest(machine)["result"] == "upgraded", machine.tail()


def test_a_version_that_has_passed_may_crash_before_it_is_kept() -> None:
    """After a reboot between its final policy and `kept` it proves itself once more. Docker brings it back by then."""
    start = Scenario()
    final = next(i for i, text in enumerate(play(start).changes, 1) if "0002-00000002/update always" in text)
    once = start.with_faults(Fault("reboot", final))
    again = [i for i, text in enumerate(play(once).changes, 1) if i > final and text.startswith("deep-agent-0002")]
    try_all(Case(once.with_faults(Fault("kill", at)), NEW) for at in again)


def test_someone_deletes_the_new_agent_before_it_is_started() -> None:
    """It is not made again: that would need create(), which sets the policy, and nobody asked for another trial."""
    start = Scenario()
    play(start.with_faults(Fault("delete-new", play(start).handed_over)), OLD)


# Two faults.


def ways(once: Scenario) -> int:
    """At how many points a second fault can come."""
    return len(play(once, ANY).changes)


@pytest.mark.parametrize(("first", "second"), [("kill", "kill"), ("kill", "reboot"), ("reboot", "kill")])
@pytest.mark.parametrize("to", ["v2", "crash"])
def test_two_faults(to: str, first: str, second: str) -> None:
    """The second one comes at any point of the way that the first one left."""
    chosen = random.Random(f"{to} {first} {second}")
    start = Scenario(to)
    begins = list(points(play(start, ANY), first))
    if not ALL:
        begins = chosen.choices(begins[:-1], k=PAIRS)
    once = [start.with_faults(Fault(first, at)) for at in begins]
    pairs = []
    for at, one, length in zip(begins, once, in_parallel(ways, once), strict=True):
        rest = range(at + 1, length + 1)
        pairs += [one.with_faults(Fault(second, n)) for n in (rest if ALL else [chosen.choice(rest)])]
    try_all(Case(pair, allowed(second, to, False)) for pair in pairs)


# When nobody can or may go on.


@pytest.mark.parametrize("trouble", ["an error", "no answer", "no folder"])
def test_a_log_that_can_not_be_saved_does_not_stop_the_way_back(trouble: str) -> None:
    with Machine() as machine:
        install(machine)
        machine.run(5)
        if trouble == "no folder":
            (machine.state / "logs").rmdir()
        real = machine.engine.request
        waited = []

        def request(method: str, target: str, body: Json | None, timeout: float) -> tuple[int, Any]:
            if "/logs" not in target or "tail=1000" not in target or trouble == "no folder":
                return real(method, target, body, timeout)
            waited.append(timeout)
            if trouble == "an error":
                return 500, "the log is damaged"
            machine.sleep(timeout)
            raise DockerTimeout("nothing came")

        with patch.object(machine.engine, "request", request):
            begin(machine, "crash")
            assert machine.run(LONG, Course(machine).done), machine.tail()
        op = latest(machine)
        assert op["result"] == "rolled_back", machine.tail()
        assert next(s["error"] for s in op["steps"] if s["name"] == "stop-new") is None
        assert (len(waited) == 1 and waited[0] <= 5) or trouble == "no folder", "once, and not for long"


def test_attention_deletes_nothing_and_is_tried_again_every_five_minutes() -> None:
    with Machine() as machine:
        install(machine)
        machine.run(5)
        new = begin(machine, "mute")
        assert machine.run(LONG, lambda: latest(machine)["state"] == "switching"), machine.tail()
        old_image = machine.containers[V1].image.id
        machine.broken.add(old_image)
        assert machine.run(LONG, lambda: latest(machine)["state"] == "attention"), machine.tail()
        op = latest(machine)
        reason = op["reason"]
        assert new in reason, "why the new version failed"
        failed = next(s for s in op["steps"] if s["name"] == "start-old")
        assert failed["error"] and failed["error"] != reason, "why the way back failed"
        assert failed["tries"] == 0, "it may begin anew"
        updater = op["updater"]["container"]
        for _ in range(3):
            changes = len(machine.changes)
            machine.run(limits.ATTENTION_EVERY - 5)
            assert len(machine.changes) == changes, "in between it only waits"
            assert machine.run(10, lambda: latest(machine)["state"] == "restoring"), machine.tail()
            assert machine.run(LONG, lambda: latest(machine)["state"] == "attention"), machine.tail()
            assert {V1, new, updater} <= set(machine.containers)
        machine.broken.clear()
        assert machine.run(limits.ATTENTION_EVERY + 60, Course(machine).done), machine.tail()
        assert (latest(machine)["result"], latest(machine)["reason"]) == ("rolled_back", reason)
        assert machine.containers[V1].status == "running"


@pytest.mark.parametrize("damage", ['{"format": 2, "state": "a"}', '{"format": 1, "kind": "new"}', '{"format": 1', ""])
@pytest.mark.parametrize("state", ["preparing", "switching", "restoring", "kept", "restored"])
def test_nobody_acts_on_a_journal_that_is_newer_or_damaged(damage: str, state: str) -> None:
    with Machine() as machine:
        install(machine)
        machine.run(5)
        begin(machine, "crash" if state in ("restoring", "restored") else "v2")
        assert machine.run(LONG, lambda: latest(machine)["state"] == state), machine.tail()
        path = max((machine.state / "ops").glob("*.json"))
        machine.engine.reboot()
        path.write_text(damage)
        before = {n: (c.id, c.policy) for n, c in machine.containers.items()}
        machine.run(600)
        assert {n: (c.id, c.policy) for n, c in machine.containers.items()} == before, machine.tail()
        assert path.read_text() == damage
        assert foreign(machine) == []
