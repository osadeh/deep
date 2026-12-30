"""The probe tries a new version while the old one runs, so it has to say no, and why, in one line."""

import json
from pathlib import Path

import pytest

from deep.agent.probe import probe
from deep.core.journal import Journal, Operation, State
from deep.core.space import Space
from tests.unit.docker_server import DockerServer
from tests.unit.replacing import V0, V1, side


def reason(capsys: pytest.CaptureFixture[str]) -> str:
    [line] = capsys.readouterr().out.splitlines()
    return str(json.loads(line)["reason"])


@pytest.mark.parametrize("state", ["no folder", "empty folder", "whole"])
def test_passes(server: DockerServer, tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str) -> None:
    folder = tmp_path / "state"
    if state != "no folder":
        folder.mkdir()
    if state == "whole":
        for name in ("install.json", "current.json"):
            (folder / name).write_text('{"format": 1}')
    assert probe(folder, server.path) == 0
    assert capsys.readouterr().out == ""
    assert [r.path for r in server.requests] == ["/version"], "it only looks"


@pytest.mark.parametrize("name", ["install.json", "current.json"])
@pytest.mark.parametrize("damage", [b"", b'{"format": 1, "id": "00', b"\xff\xfe\x00"])
def test_damaged_state(
    server: DockerServer, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, damage: bytes
) -> None:
    (tmp_path / name).write_bytes(damage)
    assert probe(tmp_path, server.path) == 1
    assert name in reason(capsys)


def test_unreadable_state(server: DockerServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "current.json").mkdir()
    assert probe(tmp_path, server.path) == 1
    assert "current.json" in reason(capsys)


def test_docker_is_unreachable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = str(tmp_path / "none.sock")
    assert probe(tmp_path, missing) == 1
    assert missing in reason(capsys)


def test_docker_is_too_old(server: DockerServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", "/version", body={"Version": "24.0.9", "ApiVersion": "1.43", "MinAPIVersion": "1.12"})
    assert probe(tmp_path, server.path) == 1
    assert "24.0.9" in reason(capsys)


# The journal. The new version will be asked to finish the operation that it finds there.


@pytest.fixture
def journal(tmp_path: Path) -> Path:
    """An operation is going on. Returns its file."""
    (tmp_path / "ops").mkdir()
    op = Operation("0002-00000002", side(V0, 0), side(V1, 1), side(V1, 1), state=State.PREPARING)
    Journal(tmp_path, Space(tmp_path)).create(op)
    return tmp_path / "ops/0002-00000002.json"


def test_an_operation_that_it_can_read(server: DockerServer, journal: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = journal.read_bytes()
    assert probe(journal.parents[1], server.path) == 0
    assert capsys.readouterr().out == ""
    assert journal.read_bytes() == before
    assert [p.name for p in journal.parent.iterdir()] == [journal.name]


def test_what_a_later_version_has_finished(server: DockerServer, journal: Path) -> None:
    """Otherwise there would be no way back to this version."""
    journal.write_text('{"format": 1, "kind": "server-upgrade", "state": "done"}')
    assert probe(journal.parents[1], server.path) == 0


@pytest.mark.parametrize(
    "text",
    ['{"format": 2, "phase": "new"}', '{"format": 1, "kind": "new"}', "", '{"format": 1, "id": "00', "{}"],
)
def test_a_newer_or_damaged_journal(
    server: DockerServer, journal: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    journal.write_text(text)
    assert probe(journal.parents[1], server.path) == 1
    assert journal.name in reason(capsys)
    assert journal.read_text() == text
