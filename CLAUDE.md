# Deep

Installs, runs, upgrades and removes self-hosted web tools on one or more servers, from one UI. For homes and small
organisations. Read `docs/architecture.md` before planning or changing anything; if the code and that file disagree, say so.

## Rules that decide arguments
1. Safe install, upgrade and rollback come first, Deep's own above all. A change without a tested way back isn't done.
2. After the first install, the user never needs a shell on the machine. An error that says "run this command" is a bug.
3. Tools keep running when Deep is down.
4. The server never gets Docker access. The agent takes typed operations, never commands.
5. Deep never deletes or changes a container, image, volume or network it didn't create.
6. Fast and simple for someone who doesn't know Docker. Details are there, one click deeper.

## Code
- Python (FastAPI) for server, agent and updater: one package, one image. Vue 3 and TypeScript in `web/`, with current
  Bootstrap 5 and bootstrap-vue-next; use their components and variables before writing CSS.
- Strict type checking must pass. The agent and updater stay close to the standard library.
- Deep's own UI never depends on the apps proxy.
- Every operation step is journaled before it runs and safe to repeat. Test it by killing it at each step.
- The version that is running installs the next one. Never let unproven code be the only thing that can roll back.
- UI texts go in language files. Use logical CSS (`margin-inline-start`, not `margin-left`): right-to-left must work.
- Few dependencies; each new one is named in the plan with a reason.

## Docker on this computer
- Never install Docker or another container engine on this computer. A temporary Docker-in-Docker container for tests is fine.
- Other projects' containers and volumes live here. Tests run in an isolated Docker-in-Docker started by a `make` target;
  never create, stop or remove anything on the computer's own Docker by hand.
- Machines named in `CLAUDE.local.md` are live. Don't touch them unless the user asks.

## Git
- Commit to the local `dev` branch. Each commit is one complete, working change.
- Push a feature only when it is done and the user has reviewed it, tested it and had their changes made. Before the push, scan
  all new commits for personal details.
- The repository is public. Never commit secrets, keys, or personal details: real names, email or network addresses, the
  user's other projects. That goes for docs, examples, tests and commit messages. Private notes go in `CLAUDE.local.md`.

## Hello app
- `../deep-hello` is the smallest tool Deep can install: a separate git repo, used in tests and as an example. Its visit counter
  lives in a volume, so tests can check that data survives upgrades and rollbacks.

## Agent team
- `/deep-team <task>` runs a task with the agents in `.claude/agents/`; the flow is in `.claude/skills/deep-team/`.
- `.claude/hooks/team_guard.py` keeps them away from secrets, git changes, the computer's own Docker and other machines.
  Change it together with `.claude/hooks/test_team_guard.py`.
