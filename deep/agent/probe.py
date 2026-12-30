"""Tries this version without side effects: can it start, read the state and reach Docker?"""

import json
from contextlib import suppress
from pathlib import Path

from deep.core.docker import SOCKET, Docker, DockerError, DockerUnreachable
from deep.core.journal import Journal, NewerFormat
from deep.core.space import Space

STATE = Path("/var/lib/deep")


def probe(state: Path = STATE, socket_path: str = SOCKET) -> int:
    """Returns the exit code. On failure, prints one line of JSON with the reason.

    A newer or damaged journal is a failure too, because this version would have to finish what is in it.
    """
    try:
        for name in ("install.json", "current.json"):
            read_if_present(state / name)
        with suppress(FileNotFoundError):  # nothing is installed yet
            Journal(state, Space(state)).open_operation()
        Docker(socket_path, install_id="").version()
    except (OSError, ValueError, NewerFormat, DockerError, DockerUnreachable) as e:
        print(json.dumps({"reason": str(e)}))
        return 1
    return 0


def read_if_present(path: Path) -> None:
    try:
        json.loads(path.read_text())
    except FileNotFoundError:
        pass
    except ValueError as e:
        raise ValueError(f"{path} is damaged: {e}") from e
