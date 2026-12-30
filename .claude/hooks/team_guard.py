"""PreToolUse hook of the deep-* agents. Exit 2 blocks the call and tells the agent why.

    team_guard.py readonly          Bash only from an allow-list
    team_guard.py writer PATH...    Edit and Write only inside PATH... or a temporary folder
    team_guard.py tester            Edit and Write only test files, or in a temporary folder

Every agent is kept away from secrets, from changing git state or its own rules, from this computer's own Docker (other
projects live there; tests use an isolated one, through make) and from other machines.
It catches mistakes; it is not a sandbox.
"""
import json
import re
import shlex
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = [ROOT / "data", Path.home() / ".ssh", Path.home() / ".docker", Path.home() / ".deep-release"]
RULES = [ROOT / ".claude" / d for d in ("agents", "hooks", "skills", "settings.json")] + [ROOT / ".git"]
TEMP = [Path(p).resolve() for p in ("/tmp", tempfile.gettempdir())]

READ_ONLY = re.compile(
    r"git (diff|log|show|status|blame|rev-parse|merge-base|ls-files|grep)( .*)?"
    r"|(\.venv/bin/)?(pytest|mypy|pyright|ruff check)( .*)?"
    r"|make (test|lint|e2e)[\w-]*"
    r"|docker .*"  # already limited to reading, in check_bash
    r"|(rg|ls|wc|head|tail|cat|sort|cut|grep)( .*)?"
    r"|uniq( -\w+)*"
    r"|sed -n [\d,$]+p( .*)?")
# Options that make a reading command write, run something or look inside ignored folders.
UNSAFE = {
    "git": r"--output(=.*)?|--open-files-in-pager.*|-O.*|--ext-diff|--no-index",
    "ruff": r"--(fix|unsafe-fixes|fix-only|add-noqa|output-file)(=.*)?|-o.*",
    "mypy": r"--(install-types|.*-report|junit-xml|python-executable|config-file)(=.*)?",
    "rg": r"--pre(=.*)?|--no-ignore.*|--unrestricted|-\w*u\w*",
    "grep": r"-\w*[rR]\w*|--(dereference-)?recursive",
    "sort": r"-\w*o.*|--output.*",
}
GIT_CHANGES = re.compile(
    r"\bgit\b[^|;&]*\s(add|commit|push|pull|reset|checkout|switch|restore|stash|clean|rebase|merge|cherry-pick|revert|tag|rm|mv)\b")
DOCKER_READS = re.compile(
    r"docker (version|info|ps|images|logs|inspect|(container|image|volume|network) (ls|inspect))( .*)?")
DOCKER = re.compile(r"(^|[\s/'\"])docker(-compose)?(\s|$)|docker\.sock")
REMOTE = re.compile(r"(^|[\s;&|(/])(ssh|scp|sftp|rsync)\s")
TEST_FILE = re.compile(r"tests/.*|web/.*\.test\.ts")
OFF_LIMITS = "secrets and Deep's data are off limits; use invented data"


def inside(path: Path, folders) -> bool:
    return any(path == f or f in path.parents for f in folders)


def private(text: str, cwd: Path) -> bool:
    path = (cwd / Path(text).expanduser()).resolve()
    return inside(path, PRIVATE) or path.name.startswith(".env")


def split(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def segments(tokens: list[str]) -> list[list[str]]:
    out = [[]]
    for t in tokens:
        if t and set(t) <= set("|&;()"):
            out.append([])
        else:
            out[-1].append(t)
    return [s for s in out if s]


def paths(segment: list[str]) -> list[str]:
    """The words of a command that may name a file. The pattern of a search is not one."""
    words = segment[:]
    start = 1 if words[0] in ("rg", "grep") else 2 if words[:2] == ["git", "grep"] else None
    if start and "--files" not in words:
        pattern = next((i for i in range(start, len(words)) if not words[i].startswith("-")), None)
        if pattern is not None:
            del words[pattern]
    return [part for w in words for part in re.split("[=:]", w) if part]


def changes_docker(segment: list[str]) -> bool:
    text = " ".join(segment)
    if segment[0] in ("rg", "grep", "git", "cat", "ls", "head", "tail"):
        return False
    return bool(DOCKER.search(text)) and not DOCKER_READS.fullmatch(text)


def check_bash(command: str, mode: str, cwd: Path) -> str:
    try:
        tokens = split(command)
    except ValueError:
        return "the command could not be parsed"
    parts = segments(tokens)
    if any(private(p, cwd) for s in parts for p in paths(s)):
        return OFF_LIMITS
    if GIT_CHANGES.search(command):
        return "only the supervisor changes git state"
    if REMOTE.search(command):
        return "other machines are off limits"
    if any(changes_docker(s) for s in parts):
        return "this computer's own Docker is read-only for agents; use the make targets, which run an isolated one"
    if mode == "readonly":
        chained = any(t and set(t) <= set("<>|;&()") and t != "|" for t in tokens)
        if chained or any(x in command for x in ("\n", "`", "$(")):
            return "read-only: one command, or a pipe of reading commands"
        for s in parts:
            if not READ_ONLY.fullmatch(" ".join(s)):
                return f'read-only: "{" ".join(s)[:80]}" is not on the list'
            name = Path(s[0]).name
            if name in UNSAFE and any(re.fullmatch(UNSAFE[name], t) for t in s[1:]):
                return "read-only: that option is not allowed; to search folders use rg or git grep"
    return ""


def check_write(path: Path, mode: str, allowed: list[str]) -> str:
    if inside(path, RULES):
        return "agents don't change git state or their own rules"
    if mode != "readonly" and inside(path, TEMP):
        return ""
    if mode == "tester":
        if inside(path, [ROOT]) and TEST_FILE.fullmatch(str(path.relative_to(ROOT))):
            return ""
        return "the tester may only write test files"
    if mode == "readonly" or not inside(path, [(ROOT / a).resolve() for a in allowed]):
        return f"this agent may only write to: {', '.join(allowed) or 'nothing'}"
    return ""


def check(payload: dict, mode: str, allowed: list[str]) -> str:
    tool, given = payload.get("tool_name"), payload.get("tool_input") or {}
    cwd = Path(payload.get("cwd") or ROOT)
    if tool == "Bash":
        return check_bash(given.get("command") or "", mode, cwd)
    base = given.get("file_path") or given.get("path") or "."
    globs = [given.get("glob"), given.get("pattern") if tool == "Glob" else None]
    if private(base, cwd) or any(private(str(Path(base) / g), cwd) for g in globs if g):
        return OFF_LIMITS
    if tool in ("Edit", "Write"):
        return check_write((cwd / base).resolve(), mode, allowed)
    return ""


if __name__ == "__main__":
    try:
        reason = check(json.load(sys.stdin), sys.argv[1], sys.argv[2:])
    except Exception as e:  # any other exit code would let the call through
        reason = f"the guard failed: {e!r}"
    if reason:
        print(f"Blocked: {reason}", file=sys.stderr)
        sys.exit(2)
