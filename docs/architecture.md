# Deep: architecture

Status: approved 2026-12-29. Stack changed to Python and Vue, and the apps proxy added, the same day.

Deep installs, runs, upgrades and removes self-hosted web tools on one or more servers, from one UI.
It is for homes and small organisations. After one install command, nobody should need to log in to the machine.

## Principles

1. **Every change can be undone.** Install, upgrade, rollback and remove, of tools and of Deep itself, are the same kind of
   operation: check, prepare, back up, switch, verify, then keep or roll back.
2. **Tools don't depend on Deep.** If Deep is down, being upgraded or broken, the tools keep running and stay reachable.
3. **Privilege stays small.** The server, which faces the browser, has no access to Docker. The one exception is the
   agent's recovery page: a few fixed actions behind a long code.
4. **Prepare while the old version runs.** Downloads and builds happen before anything stops.
5. **Say what will happen.** Before a change, the UI shows the permissions, expected downtime and what happens to data.

## Parts

```
 browser ──► server ── SQLite                            manager machine
    │           ▲
    │           │ agents connect out, over TLS
    │         agent ──► Docker ──► tools
    │           ├── updater (only while the agent is being replaced)
    ├───────────┴── recovery page, own port
    └──► apps proxy (Caddy, or nginx, Traefik) ──► tools

 browser ──► apps proxy ──► tools ◄── Docker ◄── agent   every other machine
```

| Part | Does | Docker access |
|---|---|---|
| **server** | UI, API, users, desired state, history, alerts. Manager machine only | none |
| **agent** | Carries out operations, backups, builds, metrics. One per machine. Serves the recovery page | yes |
| **updater** | Replaces the agent, checks it, rolls back if it fails. Serves the recovery page meanwhile | yes, briefly |
| **apps proxy** | One per machine: names, HTTPS, login check and maintenance page for the tools. Not used for Deep itself | none |
| **verifier** | Beside each proxy: checks signed login tokens locally, so protected tools work while the server is down | none |

All but the proxy are one Python program in one image, started in different roles.

- The server answers HTTPS on its own port, without the proxy. The proxy may also offer Deep under a nice name, but nothing
  depends on that: whatever happens to the proxy can be repaired from Deep's UI.
- The manager machine has an agent too, so one machine and many work the same way.
- Agents connect **out** to the server, so a machine behind a home router needs no open port for that.
- Browsers reach a tool through the proxy on that tool's machine, not through the manager. A manager outage doesn't stop
  tools: people already logged in stay in; new logins wait.
- The agent accepts a fixed set of typed operations, never "run this command", and checks each against its own policy.

## Operations

An operation is a list of steps in a journal, written to disk before each step runs. A step looks at the actual state and
moves it to the wanted one, so repeating it is safe. After a crash or reboot the agent finishes or rolls back.

- **One journal, one owner.** It is in one folder per machine, written atomically. Whoever acts, agent or updater, first
  takes a file lock there, which the kernel releases if it dies. Two can never act at once.
- **One operation per tool.** Upgrading Deep waits for all tool operations to finish and holds back new ones.
- **Containers** carry the operation's ID in their name and labels, so an interrupted create never blocks the retry.
- **Space.** Deep acts before the disk is full, because afterwards it may be too late. It refuses an operation unless there is
  room for it plus a margin, warns early, and limits its own logs, old images and backups. A 64 MB reserve for the journal and
  rollback is released while a little space is still left, not at zero, and taken back when there is room again.
- **No way back, no step.** If turning off a container's restart policy fails, it isn't stopped: on a full disk Docker can still
  stop a container but not start one.
- **Needs attention.** If rolling back fails too, Deep deletes nothing, shows what exists and what can be done, and tries again
  every five minutes.

**Upgrading a tool**

1. **Check**: free disk, ports, permissions that changed, version path, and data the snapshot can't cover.
2. **Prepare**: pull by digest or build from the commit. The old version is still serving.
3. **Hold**: the proxy shows a maintenance page and connected tools are cut off. Turn off the tool's restart policy, so a
   reboot can't wake it mid-backup, then stop it.
4. **Back up**: snapshot every writable volume, including those left out of scheduled backups.
5. **Switch**: start the new version.
6. **Verify**: containers stay up, and the health check passes (the tool's own, or an HTTP check).
7. **Keep or roll back**: on failure, restore the old version **and** its data, then reopen. No user could write through
   Deep in between.

- A **version** is recorded whole: image digest, resolved Compose file, `deep.yaml`, settings and secrets. Images built here
  are kept, since they can't be downloaded again.
- Data is restored into a **new, empty volume**. The failed one is kept until the user lets it go.
- **Not covered by undo**: host folders, outside databases, very large data the user excludes, and what the new version did to
  the outside world, such as sending mail. The UI lists these before the upgrade.
- Deep warns when a tool writes files outside any volume, because those vanish at the next upgrade.

**Rolling back later** is different, because people have used the new version. The UI offers two choices and says what each
costs: old version with today's data (may not start if the data format changed), or old version with the snapshot (loses
what was added since). A fresh snapshot is taken first, so this can be undone too.

**Removing** keeps a final backup for 30 days unless the user chooses otherwise.

## Upgrading Deep itself

This is built first, before tools, because everything depends on it.

**A release** is a signed manifest: image digests, and how to start each container as versioned data, because the *old*
version has to start the *new* one. The signature is checked at download; the digest is then recorded as trusted, so rolling
back needs neither internet nor today's key. The next key ships before it is used. Agents refuse anything older than the
recorded previous version, so an old release with a known hole can't be forced on them.

**Server.** The new version first rehearses on a copy while the old one runs. Then the old server stops, so no change is lost,
and the agent copies the database to a new volume, where the new version migrates **the copy**. The new server starts closed
for changes, is checked, and only then opens. Rolling back means starting the old server on its original volume, which nobody
touched.

**Agent.** It can't replace itself:

1. The new image is tried first without side effects: does it start, read the state, reach Docker? Nothing has stopped yet.
2. The agent starts the updater from the image that is **running now**, already proven. Only when that is ready, and there
   still is room on the disk, it hands over the journal.
3. The updater turns off the old agent's restart policy, stops it and starts the new one.
4. The new agent must prove itself, including a **rehearsal of the next upgrade**: check a signature, write the journal, use
   Docker. A container made from the new image also starts the new updater once, then plays through a whole replacement with
   the new version's own code on a small pretend Docker: a good next version must be kept, a bad one rolled back, and one
   that refuses itself must change nothing. A version that can't upgrade is a broken version.
5. If it passes, it becomes permanent. Otherwise the old one returns. The updater survives reboots; the accepted agent
   removes it. Agent and updater watch each other during an upgrade, and start the other one if it isn't alive.

- **Alive** is a file lock that each holds for its whole life, not what Docker says: after a reboot with a nearly full disk
  Docker can hide containers or call them running.
- **A pause isn't a failure.** While Docker is silent or the disk is full, nothing counts against a version. After two minutes
  of silence agent and updater exit, so that their restart gets Docker's new socket; not on trial, nor without room.
- **Fair checks.** A server that was unreachable before the upgrade doesn't count against the new agent. Timeouts don't use the
  wall clock, and the agent knows the server by its key, not by certificate dates, so a wrong clock can't fail a good version.
- **Frozen protocol.** "Hello, status, upgrade yourself" never changes, so a machine switched off for a year can still catch
  up. Everything else supports one version back.
- **Order.** Server, then agents one machine at a time, stopping at the first failure. Going back later: agents first, server
  last. A late rollback also ends all sessions, reapplies revocations, and relearns installed tools from the agents.
- **Proxy.** The new one can't be fully tested while the old one holds its ports. So: check the configuration, swap, request
  every address that worked before, and return to the old one if any fails. The agent keeps the last good configuration, and
  the proxy's certificates live in a backed-up volume.
- **Host network.** Agent and updater use the machine's network directly, because Docker can't hand a published port from one
  container to another. It adds no real privilege: the Docker socket already amounts to root. A firewall on the machine does
  apply to the recovery port, so the installer checks for one and offers to open it for the local network.
- **Recovery page.** On its own port with its own certificate, never through the proxy. The agent serves it, or the updater
  while it is in charge. Fixed actions only: retry, roll back, restore, download logs with secrets removed. It shows nothing
  before a long recovery code is entered, and limits attempts. Setup gives the address and the code.
- **Deep's own backup.** Database, encryption keys, certificate authority and agent keys are backed up on schedule. The
  installer can restore them onto a new machine.

**What can stop an upgrade, safely.** With a clock that is badly wrong, or no internet, Docker can't download: the upgrade is
refused before anything stops. Without room on the disk it is
refused too.

**Requirements.** Docker 25 or newer. If Docker is missing, the installer offers to install it.

**Limits.** The first install needs one command on the machine. So does a broken Docker, a failed disk or a machine that
won't start. And so does a disk that another program fills **completely**, or nearly on Docker 29, if the machine then
reboots or one of Deep's containers crashes: Docker itself doesn't start, or gives up restarting (measured on Docker 25, 28
and 29). A helper outside Docker could free the reserve at startup; it was left out, because it needs full rights on every
machine. Deep warns early about what it can see, including a Docker version change; it doesn't update Docker or the operating
system.

## Tools

A tool is a **Compose file plus `deep.yaml`**. Compose already describes containers, volumes and networks; `deep.yaml` adds
what it can't say. Three ways in:

- **Ready image**: the user gives an image; Deep reads its ports and volumes and asks for the rest.
- **Git repo**: with a Compose file or Dockerfile. Built with BuildKit on the target machine, pinned to a commit.
- **Compose file**: pasted or uploaded.

If there is no `deep.yaml`, a form fills it in and Deep stores the result. It can be exported and added to the tool's repo.

```yaml
deep: 1
id: recipes
name: Recipes
version: 1.4.0
web: { service: recipes, port: 8080 }
health: { path: /, start_within: 60s }
config:
  - { key: RECIPES_LANG, label: Language, type: select, options: [en, de], default: en }
  - { key: SESSION_KEY, type: secret, generate: 32 }
data:
  - { volume: data, backup: true }
backup: { mode: stop }          # stop, or a command to run first, such as pg_dump
upgrade: { from: ">=1.2" }
resources: { memory: 512M }
```

- **Updates**: registry tags (semver) or digests, and git tags or a branch, checked on a schedule. Installing them is by
  click by default; automatic per tool, in a maintenance window, if chosen.
- **Networks**: each tool gets its own, small and clear of the local network's addresses. Reaching another tool is a connection
  the user approves and sees in the UI. Tools' ports aren't published on the machine unless asked for.

- Many Compose files publish ports for use without Deep. Deep leaves out the web port and routes to the tool itself.

### Apps proxy

The proxy for the tools is **separate from Deep**: its own container, settings and life cycle. Users will change it, and a
mistake there must not take away the UI that can undo it. Only one program can own ports 80 and 443, so there is one apps
proxy per machine, not a second one for Deep.

- **What users configure**, in a form: names, HTTPS and certificates, who may enter, redirects, headers, upload size, timeouts.
  Also **addresses for things Deep didn't install**, such as a router page or Home Assistant on another machine.
- **Own settings**: an editor for the engine's own language, per address or for the whole proxy. They are kept apart from what
  Deep generates, so neither overwrites the other.
- **Every change is an operation**: checked by the engine, applied, addresses that worked before are requested again, and the
  last good settings return if one fails. Earlier versions can be restored.
- **Choice of engine**: Caddy first, as default; then nginx; then Traefik. Deep describes addresses in its own neutral form, and
  a small driver per engine translates it. Every driver must pass the same tests, security above all. Switching engine keeps
  the form's settings; own settings must be rewritten, and the UI says so first.
- **Engines aren't equal.** Traefik, for example, seems to have no built-in way to remove one cookie, which login for tools
  relies on. A driver says what it can't do, and the UI doesn't offer it, rather than being quietly less safe.
- **Own settings are powerful**: they can bypass the login check. Administrators only, shown before applying, in the audit log.

### Addresses

The installer looks at ports 80 and 443, including stopped containers that would claim them, and offers:

| Mode | Fits | Cost |
|---|---|---|
| **Own ports 80 and 443** | A machine with nothing else on it | Names must reach the machine |
| **A port per tool** | Ports taken, or no names. Default then | Tools are separated less well from Deep's login |
| **Behind an existing proxy** | An nginx or similar already there | One wildcard rule added there once; Deep generates it |

- A real domain with certificates from Let's Encrypt by DNS is recommended: nothing to install on phones and laptops. It needs a
  Caddy build with the DNS provider.
- `.local` names work, but belong to mDNS, can't get public certificates and are unreliable on some devices. They need Deep's
  own certificate authority, trusted once on every device.

## Security

Threats considered: someone on the network, a malicious or compromised tool, a stolen session, a fake update, a compromised
server process, and another website attacking a logged-in user.

- **Setup**: the installer prints a one-time code and the certificate's fingerprint, so neither a stranger nor a fake Deep can
  step in. Setup can be resumed until the recovery code is saved.
- **Login**: password with TOTP always works. Passkeys where the address allows them: they need a name and a trusted
  certificate. Google and other OIDC later. Asked again before dangerous actions.
- **One login for tools**: the proxy checks the user and the tool's allowed groups before passing a request on. No answer means
  no access. Each tool has its own cookie, never Deep's session. The proxy strips Deep's cookies and forged identity headers
  from requests, and stops tools from setting Deep's cookies. Browsers share cookies between ports, so port mode is weaker; a
  tool that publishes its own web port is flagged.
- **Permissions** are an allowlist. Compose files are resolved in a short-lived container that sees only the tool's folder: no
  Docker, no settings of Deep's. Anything not on the list is refused, and paths and links that leave the folder too. The user
  approves the resolved file, and exactly that file is deployed. Upgrades that ask for more need approval again.
- **Dangerous permissions** (privileged, Docker socket, host folders, host network and similar) are off. The switch is in the
  agent's own policy and needs the recovery code on the agent's page, so a compromised server can't turn it on.
- **Machines**: the join code contains the server's key fingerprint, so an agent can't be captured by an impostor. Each agent
  creates its own key, is approved in the UI, and can be revoked.
- **Secrets** are encrypted in the database, never logged, and not shown again after saving.
- **Audit log** of who did what. Exact origin checks, port included, on every change. Strict content security policy.

**What this doesn't stop.** A compromised server can still read the tools' secrets and data, and install ordinary tools. A
container shares the machine's kernel: Deep reduces what a bad tool can do, but doesn't make untrusted code safe, and the UI
shouldn't suggest it does. Building a git repo runs that repo's code, with limits on resources but with network access.

## Maintenance

- **Metrics**: CPU, memory, disk and network, per machine and per container. 10 seconds kept for an hour, 1 minute for a day,
  15 minutes for 30 days. Kept in SQLite; no Prometheus needed.
- **Disk**: space per tool (images, volumes, logs, backups), with a forecast. Deep removes only images and build cache it
  created and no longer needs for rollback. It never prunes volumes or anything it didn't create.
- **Logs**: size limits set on each container Deep starts; its own logs rotate too. Search and download in the UI.
- **Alerts**: low disk, high memory, restart loops, failed health checks, failed backups, machine unreachable, certificate
  expiry, update available. By email, webhook, ntfy or Telegram. They wait before firing and say when solved.
- The manager can't report its own death, so it can ping an outside address that notices silence.
- **Backups**: restic, scheduled per tool, to disk, another machine, S3 or SFTP. Encrypted; the recovery kit from setup holds
  the key. Restores are tested on a schedule.

## Stack

| | Choice | Why |
|---|---|---|
| Backend | Python, FastAPI, Pydantic | Familiar to maintain. It ships as an image, so users need no Python |
| Database | SQLite (WAL) | Nothing to run; easy to copy consistently, which makes rollback simple |
| Frontend | Vue 3, TypeScript, Vite | Familiar to maintain |
| UI library | Bootstrap 5.3, with bootstrap-vue-next | Accessible parts, light and dark, right-to-left. Skins are changes to its CSS variables |
| Live updates | Server-sent events | One way is enough, and proxies handle it well |
| API | OpenAPI from FastAPI, typed client generated from it | A command line and plugins can use the same API later |
| Agent link | WebSocket over TLS, versioned messages | Passes home routers and proxies |
| Apps proxy | Caddy by default | Changes apply without dropping connections; own CA and Let's Encrypt included |
| Compose | The official `docker compose` | Real behaviour, not an imitation |

Python has no compiler to catch mistakes, so: strict type checking on every change, few dependencies with versions and hashes
locked, and the agent and updater use as little beyond the standard library as they can. An upgrade must never fail because of
a package it didn't need.

**UX targets**: pages open in under 200 ms on a local network; every action reacts within 100 ms; long operations show their
steps and can be left and returned to; usable on a phone; light and dark. Texts are kept in language files and the layout
supports right-to-left from the start, though translations come later.

## Order of work

Each milestone works by itself and ends with tests that break it on purpose.

1. **Deep upgrades itself.** Installer, server, agent, updater, signed releases, setup and password login, recovery page, and
   one plain page: version, upgrade, progress, roll back. No proxy yet; the server has one HTTPS port. Done when:
   - a broken server, a broken agent and an image that doesn't start each roll back unaided;
   - killing the process or rebooting at every step recovers;
   - it holds with a full disk, a wrong clock and no internet;
   - two upgrades in a row work.
2. **Tools.** Apps proxy with Caddy, the form and own settings; the three address modes; install from image, git and Compose; upgrade, roll back, remove; permissions,
   backups, TOTP. Done when deep-hello and two real tools run from the UI, and a failing upgrade restores version and data.
3. **Maintenance.** Metrics, disk, logs, alerts, off-machine backups.
4. **More machines.** Join, choose, upgrade in order, revoke.
5. **People.** Users, groups, one login for tools with the verifier, passkeys, OIDC.
6. **Later.** nginx, then Traefik, as apps proxy. Catalogue, draft `deep.yaml` from a repo, translations, skins, plugins, moving a tool between machines.

Linux first (Debian and Ubuntu, amd64 and arm64). Docker Desktop on Mac and Windows for trying it out.

## Not planned

Kubernetes, high availability of the manager, replacing Docker or managing the operating system.
