"""Choosing a role, and what agent and updater need as a container's first process."""

import os
import signal
import sys
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from deep.__main__ import main


@pytest.fixture(autouse=True)
def keep_handler() -> Iterator[None]:
    before = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, before)


@pytest.mark.parametrize("args", [[], ["server"], ["agent", "x"], ["bootstrap"], ["request-upgrade", "deep:2"]])
def test_anything_else_is_refused(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(args) == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("part", ["deep.agent.main", "deep.updater.main"])
def test_the_rehearsal_imports_agent_and_updater(monkeypatch: pytest.MonkeyPatch, part: str) -> None:
    """The role `probe` doesn't, and so it took a version for good whose updater can't even start."""
    monkeypatch.delitem(sys.modules, "deep.rehearsal.main", raising=False)
    monkeypatch.setitem(sys.modules, part, None)
    with pytest.raises(ImportError):
        main(["rehearse"])


@pytest.mark.parametrize("role", ["agent", "updater"])
def test_the_disk_is_watched_before_the_role_runs(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    seen: list[object] = []
    context = SimpleNamespace(watch=SimpleNamespace(start=lambda: seen.append("watch")))

    def run(given: object) -> int:
        seen.append(given)
        return 7

    monkeypatch.setattr("deep.core.steps.open_context", lambda: context)
    monkeypatch.setattr(f"deep.{role}.main.run", run)
    assert main([role]) == 7
    assert seen == ["watch", context]


@pytest.mark.parametrize("role", ["agent", "updater"])
def test_it_ends_when_it_is_told_to(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    monkeypatch.setattr("deep.core.steps.open_context", lambda: SimpleNamespace(watch=SimpleNamespace(start=int)))
    monkeypatch.setattr(f"deep.{role}.main.run", lambda _: os.kill(os.getpid(), signal.SIGTERM))
    with pytest.raises(SystemExit) as e:
        main([role])
    assert e.value.code == 0
