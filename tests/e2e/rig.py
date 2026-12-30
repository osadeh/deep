"""An isolated machine with its own Docker, for tests to break.

It is one privileged Docker-in-Docker container without a network. On the computer's own Docker, this file creates only
containers and volumes labelled deep.test=rig, and removes only what has that label.
"""

import fcntl
import functools
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parents[2]
ENGINE = os.environ.get("DEEP_E2E_ENGINE", "28")
BUILD_ENGINE = "28"  # always the same, because the build cache stays
ENGINES = {
    "25": "docker:25-dind@sha256:b41d0183012e2334aacd4e0b8e339b89246c4fdb7eada6cc86b0355f41328549",
    "28": "docker:28-dind@sha256:2a232a42256f70d78e3cc5d2b5d6b3276710a0de0596c145f627ecfae90282ac",
    "29": "docker:29-dind@sha256:2e5afaf0dca61bfd7da2939d4d446772b9fdcd2f9da0d18a4613d4a454dfb30c",
}
LABEL = "deep.test=rig"
RUN = "deep.rig=run"  # removed after every run
CACHE = "deep.rig=cache"  # kept until make e2e-clean

IMAGE = "deep:e2e"
UNIT_IMAGE = "deep-unit:e2e"
# Versions of Deep for the tests, as deep:<name>. Each is a stage with that name in images/variants.Dockerfile, which
# starts from IMAGE and can copy files from tests/e2e/images.
VARIANTS = (
    "v1", "v2", "v3", "no-start", "crash", "hang", "cannot-upgrade", "dies-late",
    "broken-updater", "broken-restore", "broken-finish",
)  # fmt: skip
IMAGES = {IMAGE: "deep.tar", UNIT_IMAGE: "unit.tar"}  # deep.tar has the variants too
IMAGES_VOLUME = "deep-rig-images"  # the tar files and mkfs, mounted read-only in every rig
BUILD_VOLUME = "deep-rig-build"  # the build cache

DATA = "/var/lib/docker"
BALLAST = f"{DATA}/ballast"

# Docker's data is on a small disk of its own, so that a test can fill it. After a kill, the old mount must be gone
# before the new one, or two mounts would write to it. The loop at the end lets a test restart Docker without a reboot.
MACHINE = r"""
if [ -n "$DISK" ]; then
    image=/var/lib/docker/$DISK_NAME.img
    if [ ! -e "$image" ]; then
        truncate -s "$DISK" "$image.new" || exit 1
        LD_LIBRARY_PATH=/images/mkfs /images/mkfs/mkfs.ext4 -q -m 0 "$image.new" && mv "$image.new" "$image" || exit 1
    fi
    while grep -qs "$DISK_NAME" /sys/block/loop*/loop/backing_file; do sleep 0.1; done
    for n in $(seq 0 31); do [ -e /dev/loop$n ] || mknod /dev/loop$n b 7 $n; done
    tries=0
    until mount -o loop "$image" /var/lib/docker; do
        tries=$((tries + 1)); [ $tries -lt 20 ] || exit 1; sleep 0.2
    done
fi
stopping=
trap 'stopping=1; kill "$pid"' TERM
while [ -z "$stopping" ]; do
    dockerd-entrypoint.sh dockerd --host=unix:///var/run/docker.sock & pid=$!
    while kill -0 "$pid" 2>/dev/null; do wait "$pid"; done
    sleep 0.2
done
"""

EMPTY = """
each() { xargs -r "$@" >/dev/null; }
docker ps -aq | each docker rm -f
docker volume ls -q | each docker volume rm -f
docker network ls -q --filter type=custom | each docker network rm
"""


class RigError(Exception):
    """A command failed. The message has its output."""


def run(command: list[str], *, stdin: str | bytes = b"", timeout: float = 120) -> str:
    data = stdin.encode() if isinstance(stdin, str) else stdin
    try:
        done = subprocess.run(command, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RigError(f"{command} took longer than {timeout} s") from e
    if done.returncode:
        output = (done.stdout + done.stderr).decode(errors="replace")
        raise RigError(f"{command} ended with {done.returncode}:\n{output}")
    return done.stdout.decode(errors="replace").strip()


@functools.cache
def endpoint() -> str:
    """Where the computer's own Docker listens. Refuses one on another machine, and stays the same for the whole run."""
    found = run(["docker", "context", "inspect", "--format={{.Endpoints.docker.Host}}"])  # knows about DOCKER_HOST too
    if not found.startswith("unix:///"):
        raise RigError(f"the rig only runs on this computer's own Docker, not on {found}")
    os.environ["DOCKER_HOST"] = found  # for the workers
    return found


def host_command(*args: str) -> list[str]:
    return ["docker", f"--host={endpoint()}", *args]


def host(*args: str, stdin: str | bytes = b"", timeout: float = 120) -> str:
    """The computer's own Docker. Only for the rig itself; tests use Rig.docker."""
    return run(host_command(*args), stdin=stdin, timeout=timeout)


def wait_for[T](what: str, condition: Callable[[], T], seconds: float = 30) -> T:
    """Returns the first true result."""
    end = time.monotonic() + seconds
    while not (result := condition()):
        if time.monotonic() > end:
            raise RigError(f"waited {seconds} s for: {what}")
        time.sleep(0.1)
    return result


class Rig:
    def __init__(self, name: str) -> None:
        self.name = name
        self._images: list[str] = []  # after start()

    def start(self) -> None:
        """Creates the machine, with Deep's image and its variants already loaded."""
        make_volume(self.name, RUN)
        self._create(ENGINE, self.name, "--network=none", "--memory=1g", "--memory-swap=1g", "--env=DISK=4G")
        self._wait_ready()
        self.load(IMAGE)
        self._images = self.images()

    def start_builder(self) -> None:
        """Instead of start: a machine with a network, more memory and a build cache that stays."""
        self._create(BUILD_ENGINE, BUILD_VOLUME, "--memory=2g", "--memory-swap=2g")
        self._wait_ready()

    def docker(self, *args: str, stdin: str | bytes = b"", timeout: float = 120) -> str:
        """Runs a Docker command on this machine and returns its output."""
        return host("exec", "-i", self.name, "docker", *args, stdin=stdin, timeout=timeout)

    def sh(self, script: str, *, stdin: str | bytes = b"", timeout: float = 120) -> str:
        """Runs a shell script on this machine, as root and outside its containers."""
        return host("exec", "-i", self.name, "sh", "-ec", script, stdin=stdin, timeout=timeout)

    def log(self, *options: str) -> str:
        """What Docker on this machine logged."""
        return run(["sh", "-c", '"$@" 2>&1', "sh", *host_command("logs", *options, self.name)])

    def load(self, image: str) -> None:
        self.docker("load", "-q", "-i", f"/images/{IMAGES[image]}")

    def images(self) -> list[str]:
        """Name and ID of each."""
        found = self.docker("image", "ls", "--no-trunc", "--format={{.Repository}}:{{.Tag}} {{.ID}}")
        return sorted(found.splitlines())

    def state(self) -> dict[str, dict[str, Any]]:
        """Everything Docker says about each container, by name."""
        for _ in range(20):
            ids = self.docker("ps", "-aq", "--no-trunc").split()
            try:
                found = json.loads(self.docker("inspect", "--type=container", *ids)) if ids else []
            except RigError as e:
                if "no such container" in str(e).lower():
                    continue  # it was removed after it was listed, so look again
                raise
            return {c["Name"].removeprefix("/"): c for c in found}
        raise RigError("containers disappear all the time")

    def crash(self, container: str) -> None:
        """Kills its main process from outside, which Docker sees as a crash. Docker's own kill counts as a stop."""
        pid = self.docker("inspect", "--type=container", "--format={{.State.Pid}}", container)
        if pid == "0":
            raise RigError(f"{container} isn't running")
        self.sh(f"kill -9 {pid}")

    def reboot(self, hard: bool = True) -> None:
        """Hard is like pulling the plug, except that what was written is kept."""
        host(*(["kill"] if hard else ["stop", "--time=60"]), self.name)
        host("start", self.name)
        self._wait_ready()

    def restart_docker(self, live_restore: bool = False) -> None:
        """Restarts only Docker. With live_restore, the containers keep running meanwhile."""
        config = json.dumps({"live-restore": live_restore})
        old = self.sh("cat /run/docker.pid")
        self.sh("mkdir -p /etc/docker; cat > /etc/docker/daemon.json; kill -HUP $(cat /run/docker.pid)", stdin=config)
        wanted = str(live_restore).lower()
        wait_for("the new settings", lambda: self.docker("info", "--format={{.LiveRestoreEnabled}}") == wanted)
        self.sh(f"kill {old}; while kill -0 {old} 2>/dev/null; do sleep 0.1; done")
        self._wait_ready()

    def fill_disk(self, leave: int = 0) -> None:
        """Fills the disk with Docker's data, up to this many bytes. Deleting BALLAST or reset() empties it again.

        Tries a few times, because something may be freed late.
        """
        for _ in range(5):
            size = self.free_disk() - leave
            self.sh(f"""
                end=$(stat -c %s {BALLAST} 2>/dev/null || echo 0)
                [ {size} -le 0 ] || fallocate -o $end -l {size} {BALLAST} || true
                [ {leave} -gt 0 ] || cat /dev/zero 2>/dev/null >> {BALLAST}.rest || true
                sync
            """)
            if (free := self.free_disk()) <= leave + 16384:
                return
            time.sleep(0.5)
        raise RigError(f"the disk isn't full: {free} bytes are free, not {leave}")

    def free_disk(self) -> int:
        """In bytes. The disk keeps nothing for root, so it is the same for everyone."""
        blocks, size = self.sh(f"stat -f -c '%a %S' {DATA}").split()
        return int(blocks) * int(size)

    def reset(self) -> None:
        """Back to how start() left it."""
        self.sh(f"rm -f {BALLAST} {BALLAST}.rest")
        # After a start on a nearly full disk, Docker 29 may not list all its containers until it is restarted.
        left = f"ls -A {DATA}/containers"
        if self.sh(f"{EMPTY}{left}; ls /etc/docker/daemon.json 2>/dev/null || true"):
            self.restart_docker()
            if self.sh(f"rm /etc/docker/daemon.json; {EMPTY}{left}"):
                raise RigError("Docker doesn't list all its containers")
        if self.images() != self._images:
            self.docker("image", "prune", "--all", "--force")
            self.load(IMAGE)
            if (images := self.images()) != self._images:
                raise RigError(f"these images are left: {images}")

    def remove(self) -> None:
        """Finds both by label too: something else may have this name."""
        for container in listed("ps", "--all", f"--filter=name=^{self.name}$"):
            host("rm", "--force", container)
        for volume in listed("volume", "ls", f"--filter=name=^{self.name}$"):
            host("volume", "rm", volume)

    def _create(self, engine: str, data: str, *options: str) -> None:
        make_volume(IMAGES_VOLUME, CACHE)
        host(
            "run", "--detach", "--privileged", "--init", f"--name={self.name}", f"--label={LABEL}", f"--label={RUN}",
            "--cpus=2", "--pids-limit=2000", "--tmpfs=/run", f"--env=DISK_NAME={self.name}",
            f"--volume={data}:{DATA}", f"--volume={IMAGES_VOLUME}:/images{'' if data == BUILD_VOLUME else ':ro'}",
            *options, "--entrypoint=sh", ENGINES[engine], "-c", MACHINE,
            timeout=600,  # the first time, this downloads the image
        )  # fmt: skip

    def _wait_ready(self) -> None:
        def ready() -> bool:
            try:
                self.docker("version", timeout=10)
            except RigError:
                return False
            return True

        try:
            wait_for("Docker in the rig", ready, 60)
        except RigError as e:
            raise RigError(f"{e}\n{self.log('--tail=40')}") from e


def make_volume(name: str, kind: str) -> None:
    host("volume", "create", f"--label={LABEL}", f"--label={kind}", name)
    if name not in listed("volume", "ls"):
        raise RigError(f"a volume called {name} exists and isn't ours")


def build_images() -> None:
    """Builds in a rig of its own, so nothing lands among the computer's images, and shares the results as files."""
    make_volume(BUILD_VOLUME, CACHE)
    builder = Rig("deep-rig-builder")
    try:
        builder.start_builder()
        deep = ["--build-arg=DEEP_VERSION=0.0.0-e2e", "-"]
        builder.docker("build", "-q", f"--tag={IMAGE}", *deep, stdin=context("Dockerfile", "deep"), timeout=600)
        unit = context("requirements/dev.txt", "pyproject.toml", "deep", "tests")
        file = "--file=tests/e2e/images/unit.Dockerfile"
        builder.docker("build", "-q", f"--tag={UNIT_IMAGE}", file, "-", stdin=unit, timeout=600)
        variants = {f"deep:{name}": name for name in VARIANTS}
        for image, stage in variants.items():
            options = ["--file=tests/e2e/images/variants.Dockerfile", f"--target={stage}", "-"]
            files = context("tests/e2e/images")
            builder.docker("build", "-q", f"--tag={image}", *options, stdin=files, timeout=600)
        # Docker 29's image has no mkfs.ext4.
        builder.sh("""
            mkdir -p /images/mkfs
            cp $(which mkfs.ext4) $(ldd $(which mkfs.ext4) | awk '$1 !~ /musl/ && $3 {print $3}') /images/mkfs/
        """)
        for image, tar in IMAGES.items():
            also = variants if image == IMAGE else ()
            builder.docker("save", f"--output=/images/{tar}", image, *also)
        builder.docker("image", "prune", "--force")
    finally:
        builder.remove()


def context(*paths: str) -> bytes:
    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return None if "__pycache__" in info.name else info

    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for path in paths:
            tar.add(ROOT / path, path, filter=keep)
    return out.getvalue()


def listed(*command: str, kind: str = "") -> list[str]:
    """Our containers (ps --all) or volumes (volume ls)."""
    filters = [f"--filter=label={label}" for label in (LABEL, kind) if label]
    return host(*command, "--quiet", *filters, timeout=30).split()


def lock() -> IO[str]:
    """Held during a run and while cleaning, so that one can't remove what the other uses."""
    # Not the temporary folder of the environment: two shells could have different ones.
    path = f"/tmp/deep-e2e-{os.getuid()}.lock"
    file = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        file.close()
        raise RigError("another make e2e is running") from None
    return file


def check_docker() -> None:
    """Fails at once if Docker isn't running or isn't on this computer. clean() would keep trying."""
    host("version", timeout=15)


def clean(kind: str = RUN) -> None:
    """Removes our containers, and our volumes of this kind or all of them if it is empty. Goes on after an error, and
    signals can't interrupt it.

    It looks twice, because a rig that was being created when the run was interrupted may appear late.
    """
    before = {s: signal.signal(s, signal.SIG_IGN) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        empty, error = 0, None
        end = time.monotonic() + 60
        while time.monotonic() < end:
            found = False
            for look, remove in (
                (("ps", "--all"), ("rm", "--force")),
                (("volume", "ls"), ("volume", "rm", "--force")),
            ):
                try:
                    if ours := listed(*look, kind=kind if look[0] == "volume" else ""):
                        found = True
                        host(*remove, *ours, timeout=30)
                except RigError as e:
                    found, error = True, e
            empty = 0 if found else empty + 1
            if empty == 2:
                return
            time.sleep(0.5)
        raise RigError(f"could not remove the test containers; try make e2e-clean. The last error: {error}")
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    if sys.argv[1:] == ["clean"]:
        try:
            check_docker()
            with lock():
                clean(kind="")
        except RigError as e:
            sys.exit(str(e))
    elif sys.argv[1:] == ["list"]:
        print(host("ps", "--all", f"--filter=label={LABEL}"))
        print(host("volume", "ls", f"--filter=label={LABEL}"))
    else:
        sys.exit("usage: python -m tests.e2e.rig clean|list")
