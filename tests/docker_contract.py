"""What Deep relies on Docker to do: questions, each with the one right answer.

tests/e2e/test_contract.py asks real Docker, tests/unit/test_contract.py asks the simulator. So where the simulator is
kinder than Docker, one of the two fails. All questions go through Deep's own client.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from deep.core.docker import Docker, DockerError, DockerTimeout, Json, NameTaken

ENGINES = ("25", "28", "29")
IMAGE = "deep:e2e"
NO_SPACE = "no space left on device"


class World(Protocol):
    """A machine to ask, with nothing on it but the image."""

    engine: str  # one of ENGINES
    docker: Docker

    def foreign(self, name: str) -> None:
        """Makes and starts a container that isn't Deep's."""

    def fill_disk(self) -> None:
        """Completely."""

    def empty_disk(self) -> None: ...

    def crash(self, name: str) -> None:
        """Kills its main process, not through Docker."""

    def reboot(self, comes_up: bool = True) -> None:
        """Like pulling the plug. Unless Docker can't come up, it answers afterwards."""

    def restart_docker(self, live_restore: bool = False) -> None: ...

    def eventually(self, condition: Callable[[], bool]) -> bool:
        """Whether it becomes true in the time that Docker may need."""


type Ask = Callable[[World], Any]


@dataclass(frozen=True)
class Question:
    ask: Ask
    answers: dict[str, Any]  # by engine


QUESTIONS: dict[str, Question] = {}


def answer(*same: Any, **by_engine: Any) -> Callable[[Ask], Ask]:
    """The right answer: one for all engines, or docker25=, docker28= and docker29=."""
    answers = {e: same[0] if same else by_engine[f"docker{e}"] for e in ENGINES}

    def add(ask: Ask) -> Ask:
        QUESTIONS[ask.__name__] = Question(ask, answers)
        return ask

    return add


def body(*command: str, policy: str = "no") -> Json:
    return {
        "Image": IMAGE,
        "Entrypoint": list(command or ("sleep", "infinity")),  # as a first process, sleep ignores SIGTERM
        "HostConfig": {"NetworkMode": "host", "RestartPolicy": {"Name": policy}},
    }


def make(world: World, name: str, *command: str, policy: str = "no", start: bool = True) -> str:
    made = world.docker.create(name, body(*command, policy=policy))
    if start:
        world.docker.start(name)
    return made


def state(world: World, name: str) -> str:
    """Its status and policy, such as "running always"."""
    there = world.docker.inspect(name)
    if there is None:
        return "missing"
    assert there["State"]["Running"] == (there["State"]["Status"] in ("running", "restarting"))
    return f"{there['State']['Status']} {there['HostConfig']['RestartPolicy']['Name']}"


def restarts(world: World, name: str) -> int:
    there = world.docker.inspect(name)
    assert there
    return int(there["RestartCount"])


def result(action: Callable[[], object]) -> str:
    try:
        action()
    except NameTaken:
        return "name taken"
    except DockerError as e:
        return "no space" if NO_SPACE in e.message else f"error {e.status}"
    return "ok"


def time_for_restarts(world: World) -> None:
    """Long enough for Docker to restart whatever it wants to: it restarts another container twice."""
    witness = "witness"
    make(world, witness, policy="always")
    for count in (1, 2):
        world.crash(witness)
        assert world.eventually(lambda n=count: restarts(world, witness) == n)  # type: ignore[misc]
        assert world.eventually(lambda: state(world, witness) == "running always")
    world.docker.set_restart(witness, "no")
    world.docker.stop(witness, 0)
    world.docker.remove(witness)


# Creating.


@answer(["created no", True, "created always", True, "running no"])
def create_again(world: World) -> Any:
    """The same container; the policy asked for last; what runs goes on running."""
    first = make(world, "box", start=False)
    before = state(world, "box")
    again = world.docker.create("box", body(policy="always"))
    after = state(world, "box")
    world.docker.start("box")
    third = world.docker.create("box", body())
    return [before, again == first, after, third == first, state(world, "box")]


@answer("name taken")
def create_with_a_name_that_is_taken(world: World) -> Any:
    world.foreign("box")
    return result(lambda: make(world, "box"))


@answer("error 404")
def create_from_a_missing_image(world: World) -> Any:
    return result(lambda: world.docker.create("box", {**body(), "Image": "missing:1"}))


@answer([["box", "created"], ["on", "running"]])
def find_lists_what_does_not_run_too(world: World) -> Any:
    make(world, "box", start=False)
    make(world, "on")
    world.foreign("other")
    found = world.docker.find({"deep.install": "test"})
    return sorted([c["Names"][0].removeprefix("/"), c["State"]] for c in found)


# Starting, stopping, removing.


@answer(["ok", "running no", "ok", "exited no", "ok", "running no"])
def start_and_stop_twice(world: World) -> Any:
    make(world, "box")
    docker = world.docker
    seen = [result(lambda: docker.start("box")), state(world, "box")]
    docker.stop("box", 0)
    seen += [result(lambda: docker.stop("box", 0)), state(world, "box")]
    return [*seen, result(lambda: docker.start("box")), state(world, "box")]


@answer(["error 404", "error 404", "ok", "ok"])
def what_does_not_exist(world: World) -> Any:
    docker = world.docker
    return [
        result(lambda: docker.start("box")),
        result(lambda: docker.set_restart("box", "no")),
        result(lambda: docker.stop("box", 0)),
        result(lambda: docker.remove("box")),
    ]


@answer(["error 409", "running no", "ok", "missing"])
def remove_only_what_is_stopped(world: World) -> Any:
    make(world, "box")
    seen = [result(lambda: world.docker.remove("box")), state(world, "box")]
    world.docker.stop("box", 0)
    return [*seen, result(lambda: world.docker.remove("box")), state(world, "box")]


@answer(["error 400", "created always", "ok"])
def start_what_has_no_program(world: World) -> Any:
    """Not a 404, which would look like a missing container. And `always` doesn't make Docker try again."""
    make(world, "box", "/missing", policy="always", start=False)
    seen = result(lambda: world.docker.start("box"))
    time_for_restarts(world)
    return [seen, state(world, "box"), result(lambda: world.docker.remove("box"))]


@answer([["exited no", 0], ["exited no", 1]])
def the_exit_code_is_kept(world: World) -> Any:
    seen = []
    for name in ("true", "false"):
        make(world, name, name)
        assert world.eventually(lambda n=name: state(world, n) == "exited no")  # type: ignore[misc]
        there = world.docker.inspect(name)
        assert there
        seen.append([state(world, name), there["State"]["ExitCode"]])
    return seen


@answer(["no answer", "running always", True])
def a_request_without_an_answer_is_carried_out(world: World) -> Any:
    """Docker goes on with a stop after the client has given up."""
    box = make(world, "box", policy="always")
    try:
        with world.docker._request("POST", f"/v1.44/containers/{box}/stop?t=4", timeout=1):
            seen = "an answer"
    except DockerTimeout:
        seen = "no answer"
    return [seen, state(world, "box"), world.eventually(lambda: state(world, "box") == "exited always")]


# Policies.


@answer(["running always", "exited no", "exited always"])
def a_crash(world: World) -> Any:
    """`always` brings back what crashed, but not what was stopped."""
    for name, policy in (("on", "always"), ("off", "no"), ("stopped", "always")):
        make(world, name, policy=policy)
    world.docker.stop("stopped", 0)
    world.crash("on")
    world.crash("off")
    assert world.eventually(lambda: restarts(world, "on") == 1 and state(world, "on") == "running always")
    time_for_restarts(world)
    return [state(world, "on"), state(world, "off"), state(world, "stopped")]


@answer(["exited always", "running always"])
def always_after_the_end_works_from_the_next_reboot(world: World) -> Any:
    """Changing the policy starts nothing."""
    make(world, "box")
    world.crash("box")
    assert world.eventually(lambda: state(world, "box") == "exited no")
    world.docker.set_restart("box", "always")
    time_for_restarts(world)
    seen = [state(world, "box")]
    world.reboot()
    world.eventually(lambda: state(world, "box") == "running always")
    return [*seen, state(world, "box")]


@answer([True, "exited no"])
def turned_off_between_two_restarts(world: World) -> Any:
    """Docker waits longer and longer before it restarts what ends again and again. This ends the waiting.

    In the moment when the container ends, Docker 29 can refuse: "cannot update a stopped container". So a policy change
    can fail once for no lasting reason. That can't be asked for reliably, but the simulator can do it.
    """
    make(world, "box", "false", policy="always")
    seen = world.eventually(lambda: restarts(world, "box") >= 4 and state(world, "box") == "restarting always")
    world.docker.set_restart("box", "no")
    world.docker.stop("box", 0)
    time_for_restarts(world)
    return [seen, state(world, "box")]


def after_a_restart(world: World, restart: Callable[[], None]) -> dict[str, str]:
    for policy in ("always", "no"):
        make(world, f"created-{policy}", policy=policy, start=False)
        make(world, f"stopped-{policy}", policy=policy)
        world.docker.stop(f"stopped-{policy}", 0)
        make(world, f"running-{policy}", policy=policy)
    make(world, "turned-off", policy="always")
    world.docker.set_restart("turned-off", "no")
    make(world, "turned-on")
    world.docker.set_restart("turned-on", "always")
    restart()
    back = ("stopped-always", "running-always", "turned-on")
    assert world.eventually(lambda: all(state(world, name) == "running always" for name in back))
    time_for_restarts(world)
    names = ("created-always", "created-no", "stopped-no", "running-no", "turned-off")
    return {name: state(world, name) for name in names}


AFTER_A_RESTART = {
    "created-always": "created always",
    "created-no": "created no",
    "stopped-no": "exited no",
    "running-no": "exited no",
    "turned-off": "exited no",
}


@answer(AFTER_A_RESTART)
def after_a_reboot(world: World) -> Any:
    return after_a_restart(world, world.reboot)


@answer(AFTER_A_RESTART)
def after_docker_restarts(world: World) -> Any:
    return after_a_restart(world, world.restart_docker)


@answer(["running always", "running no", 0, "running always"])
def with_live_restore_all_go_on(world: World) -> Any:
    """And what was stopped comes back, as it does without live-restore."""
    make(world, "on", policy="always")
    make(world, "off")
    make(world, "stopped", policy="always")
    world.docker.stop("stopped", 0)
    world.restart_docker(live_restore=True)
    time_for_restarts(world)
    return [state(world, "on"), state(world, "off"), restarts(world, "on"), state(world, "stopped")]


@answer([True, True])
def docker_restarts_while_a_container_waits_for_its_restart(world: World) -> Any:
    """It is started again, at once, and counting and waiting begin anew. With live-restore too."""
    seen = []
    for live_restore in (True, False):
        name = f"box-{live_restore}"
        make(world, name, "false", policy="always")
        # The next restart is due in 6 seconds, long after Docker has gone.
        assert world.eventually(lambda n=name: restarts(world, n) == 6 and state(world, n) == "restarting always")  # type: ignore[misc]
        world.restart_docker(live_restore=live_restore)
        seen.append(world.eventually(lambda n=name: 1 <= restarts(world, n) < 6))  # type: ignore[misc]
        # Docker 29 may refuse this while the container is just ending.
        assert world.eventually(lambda n=name: result(lambda: world.docker.set_restart(n, "no")) == "ok")  # type: ignore[misc]
        world.docker.stop(name, 0)
    return seen


# A completely full disk.


@answer(["no space", "missing", "ok", "created no"])
def full_create(world: World) -> Any:
    world.fill_disk()
    seen = [result(lambda: make(world, "box", start=False)), state(world, "box")]
    world.empty_disk()
    return [*seen, result(lambda: make(world, "box", start=False)), state(world, "box")]


@answer(["no space", "exited no", "ok", "running no"])
def full_start(world: World) -> Any:
    make(world, "box")
    world.docker.stop("box", 0)
    world.fill_disk()
    seen = [result(lambda: world.docker.start("box")), state(world, "box")]
    world.empty_disk()
    return [*seen, result(lambda: world.docker.start("box")), state(world, "box")]


@answer(["no space", "running always", "running always"])
def full_policy_change(world: World) -> Any:
    """It fails, and the old policy holds: then, and after a reboot."""
    make(world, "box", policy="always")
    world.fill_disk()
    seen = [result(lambda: world.docker.set_restart("box", "no")), state(world, "box")]
    world.empty_disk()
    world.reboot()
    world.eventually(lambda: state(world, "box") == "running always")
    return [*seen, state(world, "box")]


@answer(["no space", "ok", "running always"])
def full_and_nothing_to_change(world: World) -> Any:
    """Even the policy it has already can't be set. Starting what runs, and create() of the same, succeed."""
    box = make(world, "box", policy="always")
    world.fill_disk()
    seen = [result(lambda: world.docker.set_restart("box", "always")), result(lambda: world.docker.start("box"))]
    assert world.docker.create("box", body(policy="always")) == box
    return [*seen, state(world, "box")]


@answer(["ok", "exited no", "exited no"])
def full_stop(world: World) -> Any:
    """That is why nothing may be stopped before it is certain that something can be started."""
    make(world, "box")
    world.fill_disk()
    seen = [result(lambda: world.docker.stop("box", 0)), state(world, "box")]
    world.empty_disk()
    world.reboot()
    return [*seen, state(world, "box")]


@answer(["ok", "missing"])
def full_remove(world: World) -> Any:
    make(world, "box")
    world.docker.stop("box", 0)
    world.fill_disk()
    return [result(lambda: world.docker.remove("box")), state(world, "box")]


@answer(["exited no", True])
def full_looking(world: World) -> Any:
    """What ends is seen to have ended, and questions are answered."""
    make(world, "box")
    world.fill_disk()
    world.crash("box")
    ended = world.eventually(lambda: state(world, "box") == "exited no")
    found = [c["State"] for c in world.docker.find({"deep.install": "test"})]
    assert found == ["exited"]
    return [state(world, "box"), ended and world.docker.image(IMAGE) is not None and world.docker.answers()]


@answer(
    docker25=["running always", 1, "running always", "ok"],
    docker28=["exited always", 1, "exited always", "ok"],
    docker29=["exited always", 1, "exited always", "ok"],
)
def full_crash(world: World) -> Any:
    """On Docker 25 a restart needs no space, unlike a start. The others give up after one try, also when there is room
    again."""
    make(world, "box", policy="always")
    world.fill_disk()
    world.crash("box")
    assert world.eventually(lambda: restarts(world, "box") == 1)
    if world.engine == "25":
        world.eventually(lambda: state(world, "box") == "running always")
    else:
        world.eventually(lambda: state(world, "box") == "exited always")
    seen = [state(world, "box"), restarts(world, "box")]
    world.empty_disk()
    time_for_restarts(world)
    return [*seen, state(world, "box"), result(lambda: world.docker.start("box"))]


@answer([False, True, "running always", "exited no"])
def full_reboot(world: World) -> Any:
    """Docker stays down until something outside it makes room."""
    make(world, "on", policy="always")
    make(world, "off")
    world.fill_disk()
    world.reboot(comes_up=False)
    seen = [world.docker.answers()]
    world.empty_disk()
    seen.append(world.eventually(world.docker.answers))
    world.eventually(lambda: state(world, "on") == "running always")
    return [*seen, state(world, "on"), state(world, "off")]


def check(world: World, name: str) -> None:
    question = QUESTIONS[name]
    seen, right = question.ask(world), question.answers[world.engine]
    assert seen == right, f"Docker {world.engine}, {name}: {json.dumps(seen)}, not {json.dumps(right)}"
