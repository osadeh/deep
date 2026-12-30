"""A file is the old one or the new one, also when the disk is full at the worst moment."""

import errno
import os
from pathlib import Path

import pytest

from deep.core.files import Damaged, read_json, write_atomic
from deep.core.space import NoRoom, Space


class Disk:
    """Fails at one of the calls that write, as long as the reserve exists or always."""

    def __init__(self, space: Space, monkeypatch: pytest.MonkeyPatch, code: int = errno.ENOSPC) -> None:
        self.space, self.code = space, code
        self.fails_at, self.helps, self.calls, self.log = 0, True, 0, list[str]()
        for name in ("open", "fsync", "replace"):
            monkeypatch.setattr(os, name, self.wrap(name, getattr(os, name)))
        monkeypatch.setattr(Path, "replace", lambda path, target: os.replace(path, target))

    def wrap(self, name: str, real: object) -> object:
        def call(*args: object, **more: object) -> object:
            self.calls += 1
            self.log.append(name)
            if self.calls == self.fails_at or (self.calls > self.fails_at > 0 and not self.helps):
                raise OSError(self.code, os.strerror(self.code))
            assert callable(real)
            return real(*args, **more)

        return call


@pytest.fixture
def space(tmp_path: Path) -> Space:
    (tmp_path / "state").mkdir()
    space = Space(tmp_path / "state")
    space.refill()
    return space


@pytest.fixture
def path(space: Space) -> Path:
    path = space.folder / "file"
    path.write_bytes(b"old")
    return path


def test_writes_and_replaces(space: Space, path: Path) -> None:
    write_atomic(path, b"new", space)
    assert path.read_bytes() == b"new"
    assert path.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in space.folder.iterdir()) == ["file", "reserve"]


def test_everything_is_on_the_disk_before_and_after_the_rename(
    space: Space, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = Disk(space, monkeypatch)
    write_atomic(path, b"new", space)
    assert disk.log == ["open", "fsync", "replace", "open", "fsync"]


@pytest.mark.parametrize("fails_at", range(1, 6))
def test_a_full_disk_releases_the_reserve_and_tries_again(
    space: Space, path: Path, monkeypatch: pytest.MonkeyPatch, fails_at: int
) -> None:
    Disk(space, monkeypatch).fails_at = fails_at
    write_atomic(path, b"new", space)
    assert path.read_bytes() == b"new"
    assert [p.name for p in space.folder.iterdir()] == ["file"]


@pytest.mark.parametrize("fails_at", range(1, 6))
def test_still_full_without_the_reserve(
    space: Space, path: Path, monkeypatch: pytest.MonkeyPatch, fails_at: int
) -> None:
    disk = Disk(space, monkeypatch)
    disk.fails_at, disk.helps = fails_at, False
    with pytest.raises(NoRoom, match="file"):
        write_atomic(path, b"new", space)
    assert path.read_bytes() == (b"old" if fails_at <= 3 else b"new"), "whole, one or the other"
    assert [p.name for p in space.folder.iterdir()] == ["file"]


def test_another_error_is_passed_on_and_keeps_the_reserve(
    space: Space, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = Disk(space, monkeypatch, errno.EIO)
    disk.fails_at = 2
    with pytest.raises(OSError, match="Input/output") as e:
        write_atomic(path, b"new", space)
    assert not isinstance(e.value, NoRoom)
    assert space.has_reserve()
    assert path.read_bytes() == b"old"


def test_what_a_kill_left_behind_does_not_matter(space: Space, path: Path) -> None:
    path.with_name("file.new").write_bytes(b"a much longer text, cut off somewh")
    write_atomic(path, b"new", space)
    assert path.read_bytes() == b"new"


def test_reads_an_object(tmp_path: Path) -> None:
    (tmp_path / "file").write_text('{"format": 1}')
    assert read_json(tmp_path / "file") == {"format": 1}
    with pytest.raises(FileNotFoundError):
        read_json(tmp_path / "missing")


@pytest.mark.parametrize("damage", [b"", b'{"format": 1, "id": "00', b"\xff\xfe\x00", b"[]", b"null", b"\0" * 100])
def test_damage_is_not_guessed_at(tmp_path: Path, damage: bytes) -> None:
    (tmp_path / "file").write_bytes(damage)
    with pytest.raises(Damaged, match="file is damaged"):
        read_json(tmp_path / "file")
