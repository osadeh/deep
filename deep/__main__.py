"""python -m deep ROLE. Each role imports only its own code."""

import signal
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from deep.core.steps import Context

USAGE = "usage: python -m deep agent | updater | probe | rehearse | bootstrap IMAGE | request-upgrade IMAGE VERSION"


def main(args: list[str]) -> int:
    match args:
        case ["agent"]:
            from deep.agent.main import run as run_agent

            return serve(run_agent)
        case ["updater"]:
            from deep.updater.main import run as run_updater

            return serve(run_updater)
        case ["probe"]:
            from deep.agent.probe import probe

            return probe()
        case ["rehearse"]:
            from deep.updater.rehearse import rehearse

            return rehearse()
        case ["bootstrap", image]:
            from pathlib import Path

            from deep.agent.bootstrap import bootstrap
            from deep.core.clock import Clock
            from deep.core.docker import SOCKET, Docker
            from deep.core.spec import STATE

            print(bootstrap(image, Path(STATE), lambda install: Docker(SOCKET, install), Clock()))
            return 0
        case ["request-upgrade", image, version]:
            from deep.agent.request import request_upgrade
            from deep.core.steps import open_context

            print(request_upgrade(open_context(), image, version).id)
            return 0
    print(USAGE, file=sys.stderr)
    return 2


def serve(run: "Callable[[Context], int]") -> int:
    """Agent and updater. As a container's first process they would ignore SIGTERM without a handler."""
    from deep.core.steps import open_context

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    context = open_context()
    context.watch.start()
    return run(context)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
