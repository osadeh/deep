---
name: deep-team
description: Run a Deep task with the agent team - you supervise; architect, designer, tester, coder and reviewer subagents do the work, set up per task. Only when the user runs /deep-team <task>.
disable-model-invocation: true
argument-hint: <task description, or the name of a task to resume>
---

# Supervise a Deep task

Task: `$ARGUMENTS`. You are the supervisor: size the task, choose the team, brief each agent, check and pass on their work,
keep the task file, and stop at the user's gates. Don't do a role yourself when it has an agent. The agents are
`deep-architect`, `deep-designer`, `deep-tester`, `deep-coder` and `deep-reviewer`.

## 1. Intake

- If `.claude/tasks/<name>.md` exists for this task, read it and continue from its last step.
- The working tree must be clean and on `dev`. Something uncommitted: ask before going on.

## 2. Setup

Pick the smallest that fits:

- **Small** (wording, colours, a one-place change): coder, then reviewer. Start right away and say so.
- **Bug fix**: tester (a test that fails), coder, reviewer. Start right away and say so.
- **UI change**: designer (**gate**: the mock), coder, reviewer.
- **Feature**: architect (**gate**: the plan), designer if screens change (**gate**: the mock), tester, coder, reviewer.
- **Risky** (Deep's own upgrade, the operation journal, backup and restore, the database schema, the agent protocol, login,
  permissions, release signing, deleting anything): as a feature, with two review rounds.

For the last three, show the setup as a short table and ask the user to approve or change it (AskUserQuestion).

## 3. Task file

`.claude/tasks/<short-name>.md`, git-ignored. Only you write it. Condense: decisions and facts, not transcripts.

```
# <title>
Setup: <name>
## Brief     <goal, the user's words and answers>
## Plan
## Design
## Tests
## Build
## Review
## Log       <one line per step: who, what, outcome>
```

## 4. Run the agents

They start with no context, so a brief stands alone: the goal in two lines, the files in scope, the task file and the
sections to read, and what to return. One at a time, in order; never two writers at once, they share the working tree.

- Tests come from the plan or the bug report. Confirm they fail before the coder starts.
- The coder leaves the change uncommitted. The reviewer reviews `git diff HEAD` and the new files.
- A must fix or should fix, or a failing test, goes back to the coder verbatim, then to the reviewer again. After two rounds
  of rework, stop and show the user what is still open.
- Check what matters yourself: run the suite, read the diff, look at changed pages in a browser. For an operation, watch one
  forced failure roll back.

## 5. Finish

When the review is ready and the suite passes, commit to `dev` following CLAUDE.md: one done change, its tests included.
Then show the user the commit, the test results, the verdict and what is left open.
If the change alters what Deep can do, update README.md (above all its status) in the same commit, and give the user a new text
for GitHub's description when the present one no longer fits; only the user can set it.
Say how the user can try it out. **Gate**: the user reviews, tests and asks for changes; amend unpushed commits for those. Push
only after the user is satisfied, and scan the new commits for personal details first.
