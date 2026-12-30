"""What Deep's upgrade of itself relies on Docker to do. The numbers are those of the milestone's plan.

If one fails with a new Docker, the upgrade isn't safe there, even if Deep's own tests pass.
"""

import json

import pytest

from tests.e2e.rig import BALLAST, DATA, ENGINE, IMAGE, Rig, RigError, host, wait_for

SLEEP = ("--entrypoint=sleep", IMAGE, "infinity")
EMPTY_TAR = bytes(1024)
SOCKET = "--volume=/var/run/docker.sock:/var/run/docker.sock"
NO_SPACE = "no space left on device"
KB, MB = 1 << 10, 1 << 20


def start(rig: Rig, name: str, *options: str, policy: str = "no") -> None:
    rig.docker("run", "--detach", f"--name={name}", f"--restart={policy}", *(options or SLEEP))


def python(code: str) -> tuple[str, ...]:
    return ("--entrypoint=python", IMAGE, "-c", code)


def running(rig: Rig) -> set[str]:
    return {name for name, c in rig.state().items() if c["State"]["Running"]}


def says(rig: Rig, name: str, text: str) -> None:
    wait_for(f"{name} to say {text}", lambda: text in rig.docker("logs", name))


def restart(rig: Rig, how: str) -> None:
    if how == "docker":
        rig.restart_docker()
    else:
        rig.reboot(hard=True)


@pytest.mark.parametrize("how", ["docker", "machine"])
def test_e1_always_comes_back_and_no_never_does(rig: Rig, how: str) -> None:
    for policy in ("always", "no"):
        start(rig, f"{policy}-running", policy=policy)
        start(rig, f"{policy}-stopped", policy=policy)
        rig.docker("stop", "--time=0", f"{policy}-stopped")
    before = rig.state()
    restart(rig, how)
    wait_for("both", lambda: {"always-running", "always-stopped"} <= running(rig))
    after = rig.state()
    for name in ("no-running", "no-stopped"):
        assert after[name]["State"]["StartedAt"] == before[name]["State"]["StartedAt"], f"{name} was started"


@pytest.mark.parametrize("how", ["docker", "machine"])
def test_e2_a_changed_policy_holds(rig: Rig, how: str) -> None:
    for name, old in [("running-on", "no"), ("stopped-on", "no"), ("running-off", "always"), ("stopped-off", "always")]:
        start(rig, name, policy=old)
        if name.startswith("stopped"):
            rig.docker("stop", "--time=0", name)
        rig.docker("update", "--restart=always" if old == "no" else "--restart=no", name)
    before = rig.state()
    assert before["running-off"]["State"]["Running"], "changing the policy must not stop it"
    restart(rig, how)
    wait_for("both", lambda: {"running-on", "stopped-on"} <= running(rig))
    after = rig.state()
    for name in ("running-off", "stopped-off"):
        assert after[name]["State"]["StartedAt"] == before[name]["State"]["StartedAt"], f"{name} was started"


def test_e3_created_but_never_started(rig: Rig) -> None:
    """Whether it starts with Docker may differ, and the upgrade accepts both. It must still be there and usable."""
    rig.docker("create", "--name=created", "--restart=always", *SLEEP)
    start(rig, "other", policy="always")
    before = rig.state()["created"]
    rig.reboot()
    wait_for("the other", lambda: "other" in running(rig))
    after = rig.state()["created"]
    print(f"E3, Docker {ENGINE}: a created container {'was' if after['State']['Running'] else 'was not'} started")
    assert after["Id"] == before["Id"]
    rig.docker("start", "created")
    assert "created" in running(rig)


LOCK = """
import fcntl, sys, time
file = open("/state/lock", "w")
fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("locked", flush=True)
time.sleep(float(sys.argv[1]))
"""


def test_e4_a_file_lock_works_between_containers(rig: Rig) -> None:
    state = "--volume=state:/state"
    start(rig, "holder", state, *python(LOCK), "9999")
    says(rig, "holder", "locked")
    attempt = ("run", "--rm", state, *python(LOCK), "0")
    with pytest.raises(RigError, match="BlockingIOError"):
        rig.docker(*attempt)
    rig.crash("holder")
    wait_for("the end of the holder", lambda: "holder" not in running(rig))
    rig.docker(*attempt)


@pytest.mark.parametrize("tag", ["kept", "moved to a newer image"])
def test_e5_an_image_in_use_survives_a_prune(rig: Rig, tag: str) -> None:
    unused = [rig.docker("import", "-", "unused:1", stdin=EMPTY_TAR)]
    rig.docker("create", "--name=base", *SLEEP)
    image = rig.docker("commit", "base", "mine:1")
    if tag != "kept":
        unused.append(rig.docker("commit", "--message=newer", "base", "mine:1"))
    rig.docker("rm", "base")
    rig.docker("create", "--name=spare", "--entrypoint=sleep", image, "infinity")
    rig.docker("image", "prune", "--all", "--force")
    left = rig.docker("image", "ls", "--all", "--quiet", "--no-trunc").split()
    assert image in left
    assert not set(unused) & set(left), "the prune should have removed these"
    rig.docker("start", "spare")
    rig.docker("run", "--rm", "--entrypoint=true", image)


def test_e6_an_exit_is_restarted_but_not_a_docker_kill(rig: Rig) -> None:
    start(rig, "killed", policy="always")
    rig.docker("kill", "killed")
    for code in (0, 1):
        start(rig, f"exits-{code}", *python(f"import time; time.sleep(0.3); raise SystemExit({code})"), policy="always")
    for code in (0, 1):  # twice, so Docker had more than enough time for the killed one
        wait_for(f"exit {code}", lambda name=f"exits-{code}": rig.state()[name]["RestartCount"] >= 2)  # type: ignore[misc]
    killed = rig.state()["killed"]
    assert not killed["State"]["Running"]
    assert killed["RestartCount"] == 0


# Holds the port, and closes it when a client asks for that. The client's connection stays open.
OLD_OWNER = """
import socket, time
listener = socket.create_server(("", 7444))
print("listening", flush=True)
clients = [listener.accept()[0], listener.accept()[0]]
clients[0].recv(1)
listener.close()
clients[0].send(b"!")
time.sleep(9999)
"""
# Takes the port over in one attempt. Before that, it has to be refused, or this would prove nothing.
NEW_OWNER = """
import errno, socket, sys
clients = [socket.create_connection(("127.0.0.1", 7444)) for _ in range(2)]
try:
    socket.create_server(("", 7444))
    sys.exit("two owners at once")
except OSError as e:
    assert e.errno == errno.EADDRINUSE, e
print("ready", flush=True)
if sys.argv[1] == "closes":
    clients[0].send(b"?")
assert clients[0].recv(1) == (b"!" if sys.argv[1] == "closes" else b"")
clients[1].close()
socket.create_server(("", 7444))
print("taken over", flush=True)
"""


@pytest.mark.parametrize("old", ["closes", "is killed"])
def test_e7_a_port_can_be_handed_over(rig: Rig, old: str) -> None:
    start(rig, "old", "--network=host", *python(OLD_OWNER))
    says(rig, "old", "listening")
    start(rig, "new", "--network=host", *python(NEW_OWNER), old)
    says(rig, "new", "ready")
    if old == "is killed":
        rig.docker("kill", "old")
    says(rig, "new", "taken over")


def test_e8_one_megabyte_is_enough_for_an_upgrade_and_a_reboot(rig: Rig) -> None:
    """The reserve is 64 MB, so there is plenty of room for Docker to need more some day."""
    start(rig, "old", policy="always")
    rig.docker("create", "--name=spare", *SLEEP)
    rig.fill_disk(leave=MB)
    rig.docker("create", "--name=new", *SLEEP)
    rig.docker("update", "--restart=no", "old")
    rig.docker("stop", "--time=0", "old")
    rig.docker("start", "new")
    rig.docker("update", "--restart=always", "new")
    rig.docker("rm", "spare")
    rig.reboot()
    wait_for("the new one", lambda: running(rig) == {"new"})


# Holds the reserve, and deletes it when told to.
KEEPER = """
import os, signal
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1])
print("ready", flush=True)
signal.sigwait([signal.SIGUSR1])
os.remove("/state/reserve")
signal.pause()
"""


def test_e8_a_running_container_can_make_room_on_a_full_disk(rig: Rig) -> None:
    start(rig, "keeper", "--volume=state:/state", *python(KEEPER), policy="always")
    says(rig, "keeper", "ready")
    rig.sh(f"dd if=/dev/zero of={DATA}/volumes/state/_data/reserve bs=1M count=64 2>/dev/null")
    rig.docker("create", "--name=spare", *SLEEP)
    rig.fill_disk()
    with pytest.raises(RigError, match=NO_SPACE):
        rig.docker("create", "--name=new", *SLEEP)
    with pytest.raises(RigError, match=NO_SPACE):
        rig.docker("start", "spare")
    rig.sh(f"kill -USR1 {rig.state()['keeper']['State']['Pid']}")
    wait_for("the release", lambda: rig.sh(f"[ -e {DATA}/volumes/state/_data/reserve ] || echo gone"))
    rig.docker("start", "spare")
    rig.docker("create", "--name=new", *SLEEP)
    rig.docker("start", "new")
    assert running(rig) == {"keeper", "spare", "new"}


@pytest.mark.parametrize("leave", [0, 8 * KB])
def test_e8_known_limit_nothing_runs_after_a_reboot_on_a_full_disk(rig: Rig, leave: int) -> None:
    """So nobody can release the reserve; room has to come from outside.

    Usually Docker doesn't start. Docker 29 may start with a few KB left, but then doesn't know its containers, and
    freeing space isn't enough: Docker has to be restarted too.
    """

    def answers() -> bool:
        return rig.sh("docker version >/dev/null 2>&1 && echo yes || true") == "yes"

    def processes() -> str:
        return rig.sh("pgrep -f '[s]leep infinity' || true")

    start(rig, "stays", policy="always")
    assert processes()
    rig.fill_disk(leave)
    before = len(rig.log())
    host("kill", rig.name)  # rig.reboot() would wait for Docker
    host("start", rig.name)
    failed = "failed to start daemon"
    wait_for("Docker to start or fail twice", lambda: answers() or rig.log()[before:].count(failed) >= 2)
    up = answers()
    print(f"E8, Docker {ENGINE}, {leave} bytes left: Docker {'starts without its containers' if up else 'is down'}")
    assert NO_SPACE in rig.log()[before:]
    assert not processes()
    assert not up or running(rig) == set()
    rig.sh(f"rm -f {BALLAST} {BALLAST}.rest")
    wait_for("Docker", answers, 90)
    try:
        wait_for("the container", lambda: answers() and running(rig) == {"stays"}, 10)
    except RigError:  # it may also have started just before there was room
        rig.sh("kill $(cat /run/docker.pid)")
        wait_for("the container", lambda: answers() and running(rig) == {"stays"}, 90)


def test_e8_known_limit_a_crash_on_a_full_disk_is_final(rig: Rig) -> None:
    """From Docker 28 on, it tries one restart. If that fails it gives up, even when there is room again."""
    start(rig, "unlucky", "--network=host", *SLEEP, policy="always")
    start(rig, "later", policy="always")
    rig.fill_disk()
    rig.crash("unlucky")
    wait_for("the attempt", lambda: rig.state()["unlucky"]["RestartCount"] == 1)
    if ENGINE == "25":
        wait_for("the restart", lambda: "unlucky" in running(rig))
        return
    wait_for("Docker to fail", lambda: NO_SPACE in rig.state()["unlucky"]["State"]["Error"])
    rig.sh(f"rm -f {BALLAST} {BALLAST}.rest")
    for count in (1, 2):  # restarts work again, and there was time for the other one
        rig.crash("later")
        wait_for("a restart", lambda n=count: rig.state()["later"]["RestartCount"] == n and "later" in running(rig))  # type: ignore[misc]
    assert running(rig) == {"later"}
    rig.docker("start", "unlucky")


def test_e9_a_restarted_container_gets_the_new_socket(rig: Rig) -> None:
    """With live-restore, containers outlive Docker, but the socket they have mounted doesn't."""
    start(rig, "agent", SOCKET, *SLEEP, policy="always")
    probe = ("exec", "agent", "python", "-m", "deep", "probe")
    rig.docker(*probe)
    pid = rig.state()["agent"]["State"]["Pid"]
    rig.restart_docker(live_restore=True)
    assert rig.state()["agent"]["State"]["Pid"] == pid, "it should have kept running"
    with pytest.raises(RigError, match="Docker doesn't answer"):
        rig.docker(*probe)
    rig.crash("agent")
    wait_for("its restart", lambda: rig.state()["agent"]["State"]["Pid"] not in (0, pid))
    rig.docker(*probe)


def test_e10_a_missing_host_folder_is_an_error_with_mounts(rig: Rig) -> None:
    with pytest.raises(RigError, match="bind source path does not exist"):
        rig.docker("create", "--name=box", "--mount=type=bind,source=/missing,target=/data", *SLEEP)
    assert rig.sh("[ -e /missing ] || echo missing") == "missing"
    assert rig.state() == {}


def test_e10_why_not_binds(rig: Rig) -> None:
    rig.docker("run", "--rm", "--volume=/made-up:/data", "--entrypoint=true", IMAGE)
    assert json.loads(rig.sh("[ -d /made-up ] && echo true; rmdir /made-up"))


STOPPING = """
kill $(cat /run/docker.pid)
for _ in $(seq 40); do
    docker version >/dev/null 2>&1 && answer=answers || answer=silent
    echo "$answer, obeys $(kill -0 OBEYS 2>/dev/null && echo runs || echo ended), deaf $(kill -0 DEAF && echo runs)"
    sleep 0.1
done
"""


def test_docker_is_silent_before_it_stops_containers(rig: Rig) -> None:
    """So the updater can't take an agent that ends with the machine for one that failed."""
    start(rig, "obeys", *python("import signal, sys; signal.signal(15, lambda *_: sys.exit()); signal.pause()"))
    start(rig, "deaf")  # Docker waits 10 seconds for this one
    pids = {name: str(c["State"]["Pid"]) for name, c in rig.state().items()}
    said = rig.sh(STOPPING.replace("OBEYS", pids["obeys"]).replace("DEAF", pids["deaf"])).splitlines()
    assert "silent, obeys ended, deaf runs" in said, said
    assert not [line for line in said if line.startswith("answers, obeys ended")], said
    wait_for("Docker to be back", lambda: rig.sh("docker version >/dev/null 2>&1 && echo yes || true"), 60)
