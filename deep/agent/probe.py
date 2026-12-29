"""Tries this version without side effects: can it start, read the state and reach Docker?"""

import json
from pathlib import Path

from deep.core.docker import SOCKET, Docker, DockerError, DockerUnreachable

STATE = Path("/var/lib/deep")


def probe(state: Path = STATE, socket_path: str = SOCKET) -> int:
    """Returns the exit code. On failure, prints one line of JSON with the reason."""
    try:
        for name in ("install.json", "current.json"):
            read_if_present(state / name)
        Docker(socket_path, install_id="").version()
    except (OSError, ValueError, DockerError, DockerUnreachable) as e:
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
