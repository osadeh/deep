# Deep

**Install, upgrade and roll back self-hosted web tools on your own servers, from one UI. Deep upgrades itself the same way.**

More and more people have web tools of their own: some they built, some they downloaded. A hosted service doesn't always
fit, because of price or privacy. Deep is meant to give those tools a home on your own machine, for a household or a small
organisation, without anyone needing to log in to that machine after the first install.

> **Early development: there is nothing to install yet.** What works today is the foundation: Deep's agent can replace
> itself with a new version, and goes back by itself if anything fails.

## What it will do

- **Install tools** from a Docker image, a git repository or a Compose file.
- **Upgrade safely.** The new version is prepared while the old one runs. If it doesn't work, both the version and its data
  go back.
- **Give every tool an address**, with HTTPS, through a reverse proxy you can configure.
- **Look after the machine**: CPU, memory, disk and network, logs, backups and alerts.
- **Manage several servers** from one place.
- Later: users with one login for all tools, translations, skins and plugins.

## Principles

1. Every change can be undone.
2. Tools keep running when Deep is down.
3. The part that faces the browser has no access to Docker.
4. Deep never touches a container it didn't create.
5. You see what will happen to your data before it happens.

## Status

| Milestone | State |
|---|---|
| 1. Deep installs, upgrades and rolls back itself | In progress: replacing the agent works; signed releases, installer and UI are next |
| 2. Tools: install, upgrade, roll back, back up | Planned |
| 3. Monitoring, logs and alerts | Planned |
| 4. More than one server | Planned |
| 5. Users and one login for all tools | Planned |

The upgrade code is tested by killing it and rebooting its machine at every step, on Docker 25, 28 and 29.

The design is in [docs/architecture.md](docs/architecture.md).

## Development

You need Python 3.12 or newer, `make`, and Docker for the end-to-end tests. Python packages go into `.venv` only.

```bash
make lint   # style and strict types
make test   # quick tests, no Docker needed
make e2e    # real Docker, inside a temporary privileged container
```

`make e2e` creates only containers and volumes with its own label, and leaves your others alone. `make e2e-clean` removes
its caches. The [Makefile](Makefile) has the longer test runs.

Written in Python. The server and UI to come will use FastAPI, SQLite, Vue and Bootstrap.

## Licence

Deep will be open source. The licence isn't chosen yet; until it is, no rights to use or change the code are granted.
