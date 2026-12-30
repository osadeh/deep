"""Files that are either the old one or the new one, never half of one."""

import errno
import json
import os
from pathlib import Path

from deep.core.docker import Json
from deep.core.space import NoRoom, Space


class Damaged(ValueError):
    """The file isn't what Deep writes."""


def write_atomic(path: Path, data: bytes, space: Space) -> None:
    """Replaces the file. On a full disk it releases the reserve and tries once more, then raises NoRoom.

    After an error the old file is whole, or in rare cases already replaced by the new one. Writing again is safe.
    """
    try:
        _write(path, data)
    except OSError as e:
        if e.errno != errno.ENOSPC:
            raise
        space.release()
        try:
            _write(path, data)
        except OSError as again:
            if again.errno != errno.ENOSPC:
                raise
            raise NoRoom(f"the disk is full, {path} can't be written") from again


def read_json(path: Path) -> Json:
    """Raises FileNotFoundError, another OSError, or Damaged if it isn't a JSON object."""
    try:
        data = json.loads(path.read_bytes())
    except ValueError as e:
        raise Damaged(f"{path} is damaged: {e}") from e
    if not isinstance(data, dict):
        raise Damaged(f"{path} is damaged: it isn't a JSON object")
    return data


def _write(path: Path, data: bytes) -> None:
    new = path.with_name(path.name + ".new")
    try:
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        new.replace(path)
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    except OSError:
        new.unlink(missing_ok=True)
        raise
