"""The only code that switches agents and updaters on and off, and that removes what is left over.

Unless it says otherwise, everything here raises DockerError, DockerUnreachable or OSError, and can then be repeated.
"""

import json
from collections.abc import Callable
from pathlib import Path

from deep.core import limits
from deep.core.clock import Deadline
from deep.core.docker import INSTALL_LABEL, DockerError, Json
from deep.core.files import Damaged, write_atomic
from deep.core.journal import FORMAT, Operation, Side, State, read_versioned, side_from_json, side_to_json
from deep.core.lock import alive_lock, is_alive
from deep.core.proof import clear_proof
from deep.core.space import NoRoom, Space
from deep.core.spec import PROBE, REHEARSAL, ContainerSpec, container_name, parse, to_docker
from deep.core.steps import Context, Final

ROLES = ("agent", "updater", "probe", "child")  # of containers that this file may remove


def make(context: Context, side: Side, policy: str) -> None:
    """Makes the container's alive file, then creates the container, or reuses it and sets its policy to this one.

    Never call it for the new agent after the step create-new: that would set its policy back to `no`.
    Locks: expects `lock`, except when watch_updater() or watch_agent() gets here through turn_on(). Also raises
    NameTaken and NameBusy (both are DockerErrors), and SpecError if this version can't start such a container.
    """
    body = to_docker(parse(side.spec), side.container, side.image, side.version, policy)
    alive_lock(context.state, side.container).create()
    context.docker.create(side.container, body)


def set_policy(context: Context, name: str, policy: str) -> None:
    """Confirmed by inspect. If it is this one already it isn't set again, because on a full disk even that fails.

    Locks: as for turn_off() and turn_on(). Raises DockerError 404 if Docker doesn't know the container.
    """
    if _policy(context, name) == policy:
        return
    context.docker.set_restart(name, policy)
    if (now := _policy(context, name)) != policy:
        raise DockerError(500, f"the restart policy of {name} is still {now}, not {policy}")


def turn_off(context: Context, name: str, successor: str | None) -> None:
    """Policy `no`, confirmed by inspect; room to start the successor if there is one (Space.need); only then stop.

    Any error before the stop leaves the container running. A container that Docker doesn't know is off if its alive
    lock is free, and otherwise DockerError 404. The successor is a container's name, used in the error's text. After a
    stop the alive lock has to be free, or it is a DockerError.
    Locks: expects `lock`. Also raises NoRoom (an OSError).
    """
    try:
        set_policy(context, name, "no")
    except DockerError as e:
        if e.status == 404 and not is_alive(context.state, name):
            return
        raise
    if successor:
        try:
            context.space.need(limits.START_ROOM)
        except NoRoom as e:
            raise NoRoom(f"{name} isn't stopped, because {successor} couldn't start: {e.strerror}") from e
    context.docker.stop(name, limits.STOP_WITHIN)
    if is_alive(context.state, name):
        raise DockerError(500, f"Docker says that {name} is stopped, but it is alive")


def turn_on(context: Context, side: Side) -> None:
    """Policy `always`, then start, which is harmless if it runs. If Docker doesn't know it, make() creates it first.

    It doesn't wait until the container is alive. Never call it for the new agent before `kept`: a trial has policy
    `no`.
    Locks: expects `lock`, except from watch_updater() and watch_agent(). Raises what make() raises.
    """
    try:
        set_policy(context, side.container, "always")
    except DockerError as e:
        if e.status != 404:
            raise
        make(context, side, "always")
    context.docker.start(side.container)


def revive(context: Context, side: Side) -> Callable[[bool], None]:
    """For wait_for_proof(): while the container isn't alive, turns it on again every REVIVE_EVERY."""
    again = Deadline(context.clock, 0)

    def absent(_: bool) -> None:
        nonlocal again
        if again.passed():
            again = Deadline(context.clock, limits.REVIVE_EVERY)
            turn_on(context, side)

    return absent


def tidy(context: Context) -> None:
    """Turns off and removes this installation's containers that nobody needs, with their alive and proof files.

    Needed are: its own container, current and previous in current.json, and all of an open operation, unless that is
    `kept`, `restored`, or `preparing` with a reason, because then it is being cleaned up. An alive file is deleted only
    after its container is gone. What Docker hides stays for the next time. What isn't listed by _removable() is left
    alone.
    If the current agent calls it, the previous one is turned off too: Docker may have hidden it when it was replaced.
    Locks: expects `lock`. Only the agent calls it. Also raises Damaged or NewerFormat, before it removes anything.
    """
    current, previous = read_current(context.state)
    op = context.journal.open_operation()
    needed = {context.container, current.container}
    if op and not _is_cleaned_up(op):
        needed |= {op.old.container, op.new.container, op.updater.container}
        needed |= {container_name(role, op.id) for role in ROLES}
    if previous:
        needed.add(previous.container)
        if context.container == current.container:
            turn_off(context, previous.container, None)
    for name in _removable(context):
        if name in needed:
            continue
        turn_off(context, name, None)
        context.docker.remove(name)
        alive_lock(context.state, name).delete()
        clear_proof(context.state, name)


def run_probe(context: Context, op: Operation) -> None:
    """Runs the new image as `probe` in a container of its own, deep-probe-<op>, and removes it again.

    Locks: expects `lock`. Raises Final if it says no or takes longer than PROBE_WITHIN.
    """
    _run_once(context, _create_once(context, op, "probe", PROBE))


def run_child(context: Context, op: Operation) -> None:
    """The new agent, on trial, does to deep-child-<op> what it will have to do to an updater: it creates it from its
    own image, changes its policy, finds it by its labels, starts it, stops and removes it. The child is a `rehearse`.

    Locks: none; the child belongs to the new agent alone. Raises what run_probe() raises.
    """
    name = _create_once(context, op, "child", REHEARSAL)
    for policy in ("always", "no"):
        set_policy(context, name, policy)
    if name not in _removable(context):
        raise DockerError(500, f"Docker doesn't list {name}")
    _run_once(context, name)


def _create_once(context: Context, op: Operation, role: str, spec: ContainerSpec) -> str:
    name = container_name(role, op.id)
    _remove(context, name)  # from an earlier try
    context.docker.create(name, to_docker(spec, name, op.new.image, op.new.version, "no"))
    return name


def _run_once(context: Context, name: str) -> None:
    docker = context.docker
    docker.start(name)
    deadline = Deadline(context.clock, limits.PROBE_WITHIN)
    while (state := _inspect(context, name)["State"])["Status"] != "exited" and not deadline.passed():
        context.clock.sleep(limits.LOOK_EVERY)
    said = docker.logs(name, limits.REASON_LINES).strip()
    _remove(context, name)
    if state["Status"] != "exited":
        raise Final(f"the new version took longer than {limits.PROBE_WITHIN:g} s to check itself. {said}")
    if state["ExitCode"] != 0:
        raise Final(f"the new version says no, with exit code {state['ExitCode']}. {said}")


def read_current(state: Path) -> tuple[Side, Side | None]:
    """The current and the previous agent, from current.json: {"format": 1, "current": Side, "previous": Side or null}.

    Locks: none. Raises FileNotFoundError, Damaged, or NewerFormat if its format is higher.
    """
    path = state / "current.json"
    data = read_versioned(path)
    try:
        current, previous = data["current"], data["previous"]
        return side_from_json(current), None if previous is None else side_from_json(previous)
    except (KeyError, ValueError) as e:
        raise Damaged(f"{path} is damaged: {e!r}") from e


def write_current(state: Path, current: Side, previous: Side | None, space: Space) -> None:
    """Replaces current.json.

    Locks: expects `lock`. Raises NoRoom or another OSError, and nothing about Docker.
    """
    sides = {"current": side_to_json(current), "previous": side_to_json(previous) if previous else None}
    write_atomic(state / "current.json", json.dumps({"format": FORMAT, **sides}, indent=1).encode(), space)


def _is_cleaned_up(op: Operation) -> bool:
    return op.state in (State.KEPT, State.RESTORED) or (op.state == State.PREPARING and op.reason is not None)


def _removable(context: Context) -> list[str]:
    """This installation's agents, updaters, probes and children. Each has the name that its own labels ask for:
    whatever else has the labels, such as a copy that someone made, isn't one of them."""
    names = []
    for found in context.docker.find({INSTALL_LABEL: context.install}):
        labels = found["Labels"]
        role, op_id = labels.get("deep.role"), labels.get("deep.op")
        if role in ROLES and f"/{container_name(role, str(op_id))}" in (found["Names"] or []):
            names.append(container_name(role, str(op_id)))
    return names


def _remove(context: Context, name: str) -> None:
    context.docker.stop(name, 0)
    context.docker.remove(name)


def _policy(context: Context, name: str) -> str:
    return str(_inspect(context, name)["HostConfig"]["RestartPolicy"]["Name"] or "no")


def _inspect(context: Context, name: str) -> Json:
    there = context.docker.inspect(name)
    if there is None:
        raise DockerError(404, f"no such container: {name}")
    return there
