"""Deep, installed on a rig next to other people's containers, and what must be true once an upgrade has ended."""

import base64
import json
import os
import time
from dataclasses import dataclass
from typing import Any

from tests.e2e.rig import BALLAST, DATA, Rig, RigError, wait_for

ALL = os.environ.get("DEEP_E2E_ALL") == "1"  # every point instead of the telling ones
VOLUME = f"{DATA}/volumes/deep-agent/_data"
SOCKET = "--volume=/var/run/docker.sock:/var/run/docker.sock"
STATE = "--volume=deep-agent:/var/lib/deep"
KILLED = 99  # the exit code of variant.py
RESERVE = 64 << 20
VERSIONS = {"v1": "1.0.0", "v3": "3.0.0"}  # all others are 2.0.0

# What each step changes in Docker if nothing goes wrong. First the agent acts, then the updater, then the winner.
PREPARING = {
    "pull": [],
    "try": ["create", "start", "remove probe"],
    "create-new": ["create"],
    "create-updater": ["create"],
    "start-updater": ["start"],
    "hand-over": [],
}
SWITCHING = {
    "retire-old": ["update no", "stop"],
    "start-new": ["start"],
    "prove": [],
    "keep": ["update always"],
}
CLEAN = {"clean": ["update no", "stop", "remove updater"]}
# With `cannot-upgrade`, which goes on running until it is stopped.
RESTORING = {
    "stop-new": ["stop"],
    "start-old": ["update always", "start"],
    "check-old": [],
}
CLEAN_AFTER_ROLLBACK = {"clean": ["update no", "stop", "remove updater", "remove agent"]}

FOREIGN = """
docker volume create theirs >/dev/null
docker run --detach --name=recipes --restart=always --volume=theirs:/data --entrypoint=sh deep:v1 \
    -c 'echo precious > /data/file; exec sleep infinity'
docker run --detach --name=deep-agent-0009-ffffffff --restart=always --label=deep.install=another \
    --label=deep.role=agent --entrypoint=sleep deep:v1 infinity
docker create --name=resting --label=deep.role=updater --entrypoint=sleep deep:v1 infinity
"""
FOREIGN_NAMES = {"recipes", "deep-agent-0009-ffffffff", "resting"}

# Everything in one go. Deep may be replacing a file, or not have it yet.
LOOK = f"""
exec </dev/null
cd {VOLUME}
echo "current $(base64 -w0 current.json)"
echo "op $(base64 -w0 $(ls ops/*.json | sort | tail -n1))"
echo "reserve $(stat -c %s reserve 2>/dev/null || echo 0)"
for file in alive/*; do flock -s -n "$file" true || echo "alive $(basename "$file")"; done
flock -s -n lock true || echo "locked lock"
echo "theirs $(cat {DATA}/volumes/theirs/_data/* | sha256sum | cut -c1-64)"
"""


@dataclass
class Look:
    """One moment."""

    containers: dict[str, dict[str, Any]]
    current: dict[str, Any]
    op: dict[str, Any]
    reserve: int
    alive: set[str]
    locked: bool
    theirs: str
    volumes: list[str]


class Deep:
    def __init__(self, rig: Rig, limits: dict[str, float] | None = None) -> None:
        """Version 1 runs. `limits` are other values for deep.core.limits, besides those of variant.py."""
        self.rig = rig
        self.since = rig.sh("date +%s")
        rig.sh(FOREIGN)
        rig.docker("volume", "create", "deep-agent")
        self.write("limits.json", limits or {})
        self.first = rig.docker("run", "--rm", STATE, SOCKET, "deep:v1", "bootstrap", "deep:v1")
        self.install = self.read("install.json")["install"]
        self.images = rig.images()
        self.old = self.first
        self.previous: str | None = None
        self.new = ""
        self.to = ""

    # The state folder, from outside.

    def read(self, name: str) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.rig.sh(f"cat {VOLUME}/{name}"))
        return found

    def write(self, name: str, data: object) -> None:
        """At once, so that nobody can read half of it."""
        self.rig.sh(f"cat > {VOLUME}/{name}.test; mv {VOLUME}/{name}.test {VOLUME}/{name}", stdin=json.dumps(data))

    def op(self) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.rig.sh(f"cd {VOLUME}/ops; cat $(ls *.json | sort | tail -n1)"))
        return found

    # An upgrade.

    def begin(self, to: str, point: str = "", do: str = "wait", image: str = "") -> None:
        """Asks for it. At this point (see variant.py), whoever gets there waits or ends."""
        if point:
            self.rig.sh(f"rm -f {VOLUME}/fired.json")
            self.write("fault.json", {"point": point, "do": do})
        self.to = to
        self.before = self.look()
        command = ("python", "-m", "deep", "request-upgrade", image or f"deep:{to}", VERSIONS.get(to, "2.0.0"))
        asked = self.rig.docker("exec", self.old, *command)
        self.new = f"deep-agent-{asked}"
        self.updater = f"deep-updater-{asked}"

    def reached(self, point: str, seconds: float = 90) -> str:
        """Waits until the fault has happened, and checks that it was where it should be. Returns whose it was.

        A fault that never happens fails here.
        """
        try:
            wait_for(point, lambda: self.rig.sh(f"ls {VOLUME}/fired.json 2>/dev/null || true"), seconds)
        except RigError as e:
            raise AssertionError(f"{e}\n{self.story()}") from e
        fired = self.read("fired.json")
        assert fired["point"] == point
        step, _, when = point.partition(":")
        restoring = fired["state"] in ("restoring", "restored")
        if not when:
            assert fired["state"] == step, fired
        elif step != "rehearsal":
            clean = CLEAN_AFTER_ROLLBACK if restoring else CLEAN
            changes = {**PREPARING, **SWITCHING, **RESTORING, **clean}[step]
            journaled = next((s for s in fired["steps"] if s["name"] == step), {"status": None, "tries": 0})
            done = {"before": [], "after": changes}[when] if when in ("before", "after") else changes[: int(when)]
            begun = (None, 0) if when == "before" else ("started", 1)
            assert (journaled["status"], journaled["tries"]) == begun, fired
            seen = list(fired["changes"])
            if restoring and step == "clean" and "remove child" in seen:
                # The new agent was stopped in the middle of a rehearsal, so there is one container more to remove.
                at = seen.index("remove child")
                del seen[at - 1 if at > 2 and seen[at - 1] == "stop" else at : at + 1]
                done = done if when == "after" else done[: len(seen)]
            assert when == "before" or seen == done, fired
        return str(fired["container"])

    def go_on(self) -> None:
        """Whoever waits at the point does so no more. Works on a full disk, too."""
        self.rig.sh(f"rm {VOLUME}/hold")

    def deaths(self, container: str) -> list[int]:
        """The exit codes that Docker saw, since its last start."""
        options = (f"--since={self.since}", f"--until={int(self.rig.sh('date +%s')) + 1}", "--format={{json .}}")
        said = self.rig.docker("events", *options, "--filter=event=die", f"--filter=container={container}")
        return [int(json.loads(line)["Actor"]["Attributes"]["exitCode"]) for line in said.splitlines()]

    def started_at(self, container: str) -> str:
        return str(self.rig.state()[container]["State"]["StartedAt"])

    # The disk.

    def fill_completely(self) -> None:
        """Without the reserve, so that nothing can be released."""
        self.rig.sh(f"rm -f {VOLUME}/reserve")
        self.rig.fill_disk()
        self.rig.sh(f"sync; sleep 1; cat /dev/zero >> {BALLAST}.rest || true", timeout=30)  # what is freed late

    def fill_all_but_the_reserve(self) -> None:
        """Deep may release it meanwhile, so the disk may be less full at the end."""
        self.rig.sh(f"fallocate -l {self.rig.free_disk()} {BALLAST} || cat /dev/zero > {BALLAST}.rest || true")

    def make_room(self) -> None:
        self.rig.sh(f"rm -f {BALLAST} {BALLAST}.rest")

    # The end.

    def ends(self, *results: str, reserve: bool = True, rebooted: bool = False, settles: float = 30) -> str:
        """Waits for the end, and checks that it is all new or all old, and one of these results. Returns which.

        Unless `reserve` is false, there is room for it. After a reboot, others' containers have been started again.
        """
        try:
            wait_for("the operation to be done", lambda: self.op()["state"] == "done", 150)
        except RigError as e:
            raise AssertionError(f"{e}\n{self.story()}") from e
        found: list[str] = []

        def right() -> bool:
            """The last fault may have been a crash after `done`, so the winner may still be starting."""
            found[:] = self.wrong(self.look(), reserve, rebooted)
            return not found

        try:
            wait_for("the right end", right, settles)
        except RigError:
            raise AssertionError("\n".join([*found, "", self.story()])) from None
        first = self.look()
        time.sleep(1)  # nobody may do anything any more; no result gets better by this
        second = self.look()
        again = self.wrong(second, reserve, rebooted)
        winner = second.current["current"]["container"]
        if first.containers[winner]["State"] != second.containers[winner]["State"]:
            again.append(f"{winner} doesn't go on running")
        if (images := self.rig.images()) != self.images:
            again.append(f"the images are {images}, not {self.images}")
        result = str(second.op["result"])
        if result not in results:
            again.append(f"it ended as {result} ({second.op['reason']}), not {' or '.join(results)}")
        if again:
            raise AssertionError("\n".join([*again, "", self.story()]))
        self.rig.docker("exec", winner, "python", "-m", "deep", "probe")  # with the socket that it has
        if result == "upgraded":
            self.previous, self.old = self.old, self.new
        return result

    def look(self) -> Look:
        containers = self.rig.state()
        said = [line.split(" ", 1) for line in self.rig.sh(f"{LOOK}\necho volumes $(docker volume ls -q)").splitlines()]
        only = {key: value for key, value in said if key != "alive"}

        def decoded(key: str) -> dict[str, Any]:
            found: dict[str, Any] = json.loads(base64.b64decode(only[key]) or b"{}")
            return found

        return Look(
            containers=containers,
            current=decoded("current"),
            op=decoded("op"),
            reserve=int(only["reserve"]),
            alive={value for key, value in said if key == "alive"},
            locked="locked" in only,
            theirs=only["theirs"],
            volumes=sorted(only["volumes"].split()),
        )

    def wrong(self, now: Look, reserve: bool, rebooted: bool) -> list[str]:
        problems = []
        upgraded = now.op["result"] == "upgraded"
        winner, previous = (self.new, self.old) if upgraded else (self.old, self.previous)
        ours = {
            name: f"{c['State']['Status']} {c['HostConfig']['RestartPolicy']['Name']}"
            for name, c in now.containers.items()
            if (c["Config"]["Labels"] or {}).get("deep.install") == self.install
        }
        wanted = {winner: "running always", **({previous: "exited no"} if previous else {})}
        if ours != wanted:
            problems.append(f"the containers are {ours}, not {wanted}")
        if now.alive != {winner}:
            problems.append(f"alive are {sorted(now.alive)}, not only {winner}")
        if now.locked:
            problems.append("somebody still holds the lock")
        sides = [now.current["current"], now.current["previous"]]
        if upgraded:
            image = now.containers[winner]["Image"] if winner in now.containers else None
            seen = [(s["container"], s["version"]) for s in sides if s]
            version = VERSIONS.get(self.to, "2.0.0")
            if seen != [(winner, version), (previous, self.before.current["current"]["version"])]:
                problems.append(f"current.json is about {seen}")
            if sides[0]["image"] != image or f"DEEP_VERSION={version}" not in self._env(now, winner):
                problems.append(f"current.json has the image {sides[0]['image']}, but {winner} runs {image}")
        else:
            if now.current != self.before.current:
                problems.append("current.json was changed, although nothing was upgraded")
            if not now.op["reason"]:
                problems.append("nobody says why")
        if reserve and now.reserve != RESERVE:
            problems.append(f"the reserve has {now.reserve} bytes")
        return problems + self._foreign(now, rebooted)

    def _env(self, now: Look, name: str) -> list[str]:
        return list(now.containers[name]["Config"]["Env"]) if name in now.containers else []

    def _foreign(self, now: Look, rebooted: bool) -> list[str]:
        """They have to be the same containers, with the same settings, and never stopped or started."""

        def seen(look: Look) -> dict[str, Any]:
            found = {}
            for name in FOREIGN_NAMES & set(look.containers):
                c = look.containers[name]
                found[f"{name} Running"] = c["State"]["Running"]
                for part in ("Id", "Image", "Mounts", *(() if rebooted else ("State", "RestartCount"))):
                    found[f"{name} {part}"] = c[part]
                for part in ("Config", "HostConfig"):
                    found |= {f"{name} {part}.{key}": value for key, value in c[part].items()}
                # Docker 29 itself turns null into an empty list when it starts, for all containers.
                found[f"{name} HostConfig.Dns"] = c["HostConfig"]["Dns"] or []
            return found

        problems = []
        before, after = seen(self.before), seen(now)
        if missing := FOREIGN_NAMES - set(now.containers):
            problems.append(f"others' containers are gone: {missing}")
        if changed := {k: (before.get(k), after.get(k)) for k in before | after if before.get(k) != after.get(k)}:
            problems.append(f"others' containers are different: {changed}")
        if now.theirs != self.before.theirs or now.volumes != self.before.volumes:
            problems.append(f"others' volumes are different: {now.volumes}, {now.theirs}")
        return problems

    def story(self) -> str:
        """For whoever has to find out why a test fails."""
        parts = []
        for what in (
            f"cd {VOLUME}; tail -n +1 ops/*.json current.json fired.json fault.json 2>&1 || true",
            f"ls -lR {VOLUME} | head -60",
            "docker ps --all --no-trunc --format '{{.Names}} {{.Image}} {{.Status}}'",
            "for c in $(docker ps -aq --filter label=deep.install); do"
            " docker inspect --format '--- {{.Name}} {{.HostConfig.RestartPolicy.Name}} {{json .State}}' $c;"
            " docker logs --timestamps --tail 40 $c 2>&1; done",
        ):
            try:
                parts.append(self.rig.sh(what))
            except RigError as e:
                parts.append(str(e))
        return "\n\n".join(parts)
