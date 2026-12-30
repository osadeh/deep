"""One rig per worker. The process that starts the workers builds the images first and cleans up last."""

import os
import signal
import warnings
from collections.abc import Iterator
from typing import IO

import pytest

from tests.e2e.rig import ENGINE, Rig, RigError, build_images, check_docker, clean, lock

ENABLED = os.environ.get("DEEP_E2E") == "1"  # only make sets it
HELD = pytest.StashKey[IO[str]]()


def pytest_sessionstart(session: pytest.Session) -> None:
    config = session.config
    if not ENABLED or hasattr(config, "workerinput") or config.option.collectonly:
        return
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal.default_int_handler)  # so that these clean up like Ctrl-C
    try:
        check_docker()
        config.stash[HELD] = lock()
        clean()  # what a killed run left behind
        print(f"Docker {ENGINE}: building the images", flush=True)
        build_images()
    except RigError as e:
        pytest.exit(str(e), returncode=1)


def pytest_unconfigure(config: pytest.Config) -> None:
    held = config.stash.get(HELD, None)
    if held:
        with held:
            clean()


@pytest.fixture(scope="session")
def machine(worker_id: str) -> Iterator[Rig]:
    if not ENABLED:
        pytest.skip("needs a rig: use make e2e")
    rig = Rig(f"deep-rig-{worker_id}")
    rig.start()
    yield rig
    rig.remove()


@pytest.fixture
def rig(machine: Rig) -> Rig:
    """A machine with an empty Docker, except for Deep's image and its variants."""
    try:
        machine.reset()
    except RigError as e:  # the test before broke it for good
        warnings.warn(f"the rig had to be replaced: {e}", stacklevel=1)
        machine.remove()
        machine.start()
    return machine
