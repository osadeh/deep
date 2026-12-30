"""What an operation wants and how far it got: one file per operation, ops/<id>.json, written before each step.

Everything here expects the caller to hold `lock`, except open_operation(), which anyone may call to look.
"""

import json
import os
import re
import secrets
from dataclasses import dataclass, field, fields, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from deep.core import limits
from deep.core.docker import Json
from deep.core.files import Damaged, read_json, write_atomic
from deep.core.space import Space

FORMAT = 1
KIND = "agent-upgrade"  # the only one that this version knows
FILE = re.compile(r"(\d{4,}-[0-9a-f]{8})\.json")


class NewerFormat(Exception):
    """A newer Deep wrote this, or an operation of a kind that is unknown here. Nobody of this version may act on it."""


class Forbidden(Exception):
    """This state doesn't follow from the present one."""


class OperationOpen(Exception):
    """Another operation isn't done yet."""


class State(StrEnum):
    REQUESTED = "requested"
    PREPARING = "preparing"
    SWITCHING = "switching"
    KEPT = "kept"
    RESTORING = "restoring"
    RESTORED = "restored"
    ATTENTION = "attention"
    DONE = "done"


class Status(StrEnum):
    STARTED = "started"
    DONE = "done"
    FAILED = "failed"


class Result(StrEnum):
    NOT_STARTED = "not_started"
    UPGRADED = "upgraded"
    ROLLED_BACK = "rolled_back"


NEXT = {
    State.REQUESTED: {State.PREPARING},
    State.PREPARING: {State.SWITCHING, State.DONE},
    State.SWITCHING: {State.KEPT, State.RESTORING},
    State.KEPT: {State.DONE},
    State.RESTORING: {State.RESTORED, State.ATTENTION},
    State.RESTORED: {State.DONE},
    State.ATTENTION: {State.RESTORING},
    State.DONE: set(),
}
RESULTS = {State.PREPARING: Result.NOT_STARTED, State.KEPT: Result.UPGRADED, State.RESTORED: Result.ROLLED_BACK}


# In all three, `extra` is what a newer version wrote and this one doesn't know. It is written back as it was.


@dataclass
class Side:
    """A container and all that is needed to create it again."""

    container: str
    image: str  # for the new side a name at first, and its ID once it is downloaded
    version: str
    spec: Json  # for spec.parse(), when the container is created: a journal must stay readable without knowing it
    extra: Json = field(default_factory=dict)


@dataclass
class Step:
    name: str
    status: Status
    tries: int  # how often it began in the present state of the operation
    error: str | None = None
    extra: Json = field(default_factory=dict)


@dataclass
class Operation:
    """Only Journal changes it, and only after the change is on the disk."""

    id: str
    old: Side
    new: Side
    updater: Side
    kind: str = KIND
    state: State = State.REQUESTED
    steps: list[Step] = field(default_factory=list)
    result: Result | None = None
    reason: str | None = None
    extra: Json = field(default_factory=dict)

    def tries(self, name: str) -> int:
        """How often this step began in the present state."""
        return next((s.tries for s in self.steps if s.name == name), 0)


class Journal:
    """All writing raises NoRoom or another OSError; then the Operation is unchanged and the call can be repeated."""

    def __init__(self, state: Path, space: Space) -> None:
        self._folder = state / "ops"
        self._space = space

    def new_id(self) -> str:
        """For the next operation: a counter and a random part, with no clock in it."""
        ids = self._ids()
        number = int(ids[-1].split("-")[0]) + 1 if ids else 1
        return f"{number:04}-{secrets.token_hex(4)}"

    def create(self, op: Operation) -> None:
        """Writes a new operation. Raises OperationOpen, or what open_operation() raises."""
        if (there := self.open_operation()) and there.id != op.id:
            raise OperationOpen(f"operation {there.id} isn't done yet")
        self._write(op)

    def open_operation(self) -> Operation | None:
        """The one that isn't done. Raises Damaged or NewerFormat, and then nobody may act.

        Only the newest file is read: create() makes sure that all earlier ones are done. If it is done, its kind
        doesn't matter: a later version may have finished something unknown here, and going back to this version must
        stay possible. A newer format is refused even then, because `done` could mean something else there. The probe
        finds that out before anything stops, so nothing breaks; only going back isn't possible.
        """
        ids = self._ids()
        return self._read(ids[-1]) if ids else None

    def set_state(self, op: Operation, state: State, reason: str | None = None) -> None:
        """Raises Forbidden if that isn't the way. Without a reason the earlier one stays. Every step may begin anew,
        and when the operation is done, its result follows from the state before."""
        if state not in NEXT[op.state]:
            raise Forbidden(f"operation {op.id} can't go from {op.state} to {state}")
        result = RESULTS[op.state] if state == State.DONE else None
        if state == State.DONE:
            self._prune(op)
        steps = [replace(s, tries=0) for s in op.steps]
        self._change(op, state=state, reason=reason or op.reason, result=result, steps=steps)

    def set_reason(self, op: Operation, reason: str) -> None:
        """Why it is given up, before cleaning up starts."""
        self._change(op, reason=reason)

    def set_new_image(self, op: Operation, image_id: str) -> None:
        """The ID of the downloaded image, so that a moved tag can't change what is installed."""
        self._change(op, new=replace(op.new, image=image_id))

    def begin(self, op: Operation, name: str) -> None:
        """Before the step acts. Counts, also if the step was already done: after a restart they all begin again."""
        if any(s.name == name for s in op.steps):
            self._change_step(op, name, status=Status.STARTED, tries=op.tries(name) + 1)
        else:
            self._change(op, steps=[*op.steps, Step(name, Status.STARTED, 1)])

    def finish(self, op: Operation, name: str) -> None:
        self._change_step(op, name, status=Status.DONE, error=None)

    def fail(self, op: Operation, name: str, error: str) -> None:
        """This try failed. The error stays until the step is done."""
        self._change_step(op, name, status=Status.FAILED, error=error)

    def take_back(self, op: Operation, name: str) -> None:
        """This life ends in the middle of this step, but not because of it: what it began doesn't count as a try. That
        is this step and all before it, because every life begins with the first one."""
        last = next(i for i, s in enumerate(op.steps) if s.name == name)
        steps = [replace(s, tries=max(0, s.tries - 1)) if i <= last else s for i, s in enumerate(op.steps)]
        self._change(op, steps=steps)

    def _change_step(self, op: Operation, name: str, **changes: Any) -> None:
        if not any(s.name == name for s in op.steps):
            raise ValueError(f"step {name} never began")
        self._change(op, steps=[replace(s, **changes) if s.name == name else s for s in op.steps])

    def _change(self, op: Operation, **changes: Any) -> None:
        self._write(replace(op, **changes))
        for name, value in changes.items():
            setattr(op, name, value)

    def _write(self, op: Operation) -> None:
        data = {"format": FORMAT, **_to_json(op)}
        write_atomic(self._path(op.id), json.dumps(data, indent=1).encode(), self._space)

    def _read(self, op_id: str) -> Operation | None:
        """Nothing if it is done."""
        path = self._path(op_id)
        data = read_versioned(path)
        kind = data.get("kind")
        if isinstance(kind, str) and kind != KIND:
            if data.get("state") == State.DONE:
                return None
            raise NewerFormat(f"{path} is about {kind}, which this version doesn't know")
        try:
            op = _operation(data)
            if op.id != op_id:
                raise ValueError(f"it is about {op.id}")
        except ValueError as e:
            raise Damaged(f"{path} is damaged: {e}") from e
        return None if op.state == State.DONE else op

    def _prune(self, op: Operation) -> None:
        """Leaves room for this one among those that are kept."""
        others = [i for i in self._ids() if i != op.id]
        for old in others[: max(0, len(others) - limits.OPERATIONS_KEPT + 1)]:
            self._path(old).unlink(missing_ok=True)

    def _ids(self) -> list[str]:
        """Oldest first. Raises FileNotFoundError without the folder: then this isn't Deep's state."""
        found = [m[1] for name in os.listdir(self._folder) if (m := FILE.fullmatch(name))]
        return sorted(found, key=lambda i: (int(i.split("-")[0]), i))

    def _path(self, op_id: str) -> Path:
        return self._folder / f"{op_id}.json"


def read_versioned(path: Path) -> Json:
    """One of Deep's files, without its format. Raises what read_json() raises, Damaged without a format, and
    NewerFormat."""
    data = read_json(path)
    number = data.pop("format", None)
    if type(number) is int and number > FORMAT:
        raise NewerFormat(f"{path} has format {number}, and this version knows {FORMAT}")
    if type(number) is not int or number < 1:
        raise Damaged(f"{path} is damaged: its format is {number}")
    return data


def _to_json(value: Any) -> Any:
    if isinstance(value, list):
        return [_to_json(v) for v in value]
    if not isinstance(value, Operation | Side | Step):
        return value
    known = {f.name: _to_json(getattr(value, f.name)) for f in fields(value) if f.name != "extra"}
    return {**value.extra, **known}


def side_from_json(data: Any) -> Side:
    """Raises ValueError. Also for current.json, which has the same."""
    rest = _object(data)
    return Side(
        container=_take(rest, "container", str),
        image=_take(rest, "image", str),
        version=_take(rest, "version", str),
        spec=_take(rest, "spec", dict),
        extra=rest,
    )


def side_to_json(side: Side) -> Json:
    data: Json = _to_json(side)
    return data


def _step(data: Any) -> Step:
    rest = _object(data)
    return Step(
        name=_take(rest, "name", str),
        status=Status(_take(rest, "status", str)),
        tries=_take(rest, "tries", int),
        error=_text(rest, "error"),
        extra=rest,
    )


def _operation(data: Any) -> Operation:
    rest = _object(data)
    result = _text(rest, "result")
    return Operation(
        id=_take(rest, "id", str),
        old=side_from_json(rest.pop("old", None)),
        new=side_from_json(rest.pop("new", None)),
        updater=side_from_json(rest.pop("updater", None)),
        kind=_take(rest, "kind", str),
        state=State(_take(rest, "state", str)),
        steps=[_step(s) for s in _take(rest, "steps", list)],
        result=None if result is None else Result(result),
        reason=_text(rest, "reason"),
        extra=rest,
    )


def _object(data: Any) -> Json:
    if not isinstance(data, dict):
        raise ValueError(f"{data!r} should be an object")
    return dict(data)


def _take[T](rest: Json, key: str, kind: type[T]) -> T:
    value = rest.pop(key, None)
    if not isinstance(value, kind):
        raise ValueError(f"{key} is {value!r}")
    return value


def _text(rest: Json, key: str) -> str | None:
    """Null is an answer; a missing key isn't."""
    if key in rest and rest[key] is None:
        del rest[key]
        return None
    return _take(rest, key, str)
