"""The points of an upgrade at which something can happen, as variant.py knows them."""

from dataclasses import dataclass

from tests.e2e.upgrading import ALL, CLEAN, CLEAN_AFTER_ROLLBACK, PREPARING, RESTORING, SWITCHING

GOOD, BROKEN = "v2", "cannot-upgrade"
BROKEN_LIMITS = {"PROVE_WITHIN": 8.0}  # it is found out only when this time is up


@dataclass(frozen=True)
class Point:
    to: str
    name: str

    def __str__(self) -> str:
        return f"{'back-' if self.to == BROKEN else ''}{self.name}"


def of(to: str, steps: dict[str, list[str]]) -> list[Point]:
    """Before, during and after each step. During it is: journaled as begun, and after each change but the last, because
    after that the step has done everything."""
    return [
        Point(to, f"{step}:{when}")
        for step, changes in steps.items()
        for when in ("before", *map(str, range(max(1, len(changes)))), "after")
    ]


def states(to: str, *names: str) -> list[Point]:
    return [Point(to, name) for name in names]


COMPLETE = [
    *states(GOOD, "preparing"),
    *of(GOOD, PREPARING),
    *states(GOOD, "switching"),
    *of(GOOD, SWITCHING),
    *states(GOOD, "kept"),
    *of(GOOD, CLEAN),
    *states(GOOD, "done"),
    *states(BROKEN, "restoring"),
    *of(BROKEN, RESTORING),
    *states(BROKEN, "restored"),
    *of(BROKEN, CLEAN_AFTER_ROLLBACK),
    *states(BROKEN, "done"),
]


def chosen(*telling: str) -> list[Point]:
    """All of them, or only these: `back-` is for the way back."""
    known = {str(point): point for point in COMPLETE}
    points = [known[name] for name in telling]
    return COMPLETE if ALL else points
