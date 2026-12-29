from collections.abc import Iterator

import pytest

from tests.unit.docker_server import DockerServer


@pytest.fixture
def server() -> Iterator[DockerServer]:
    with DockerServer() as running:
        yield running
