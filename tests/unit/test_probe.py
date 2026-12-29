"""The probe tries a new version while the old one runs, so it has to say no, and why, in one line."""

import json
from pathlib import Path

import pytest

from deep.agent.probe import probe
from tests.unit.docker_server import DockerServer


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
