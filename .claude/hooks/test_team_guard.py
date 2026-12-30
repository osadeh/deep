"""Run: python3 .claude/hooks/test_team_guard.py"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).with_name("team_guard.py")
ROOT = HOOK.parents[2]


def blocked(mode, tool, **given):
    payload = json.dumps({"tool_name": tool, "tool_input": given, "cwd": str(ROOT)})
    run = subprocess.run([sys.executable, str(HOOK), *mode.split()], input=payload, text=True, capture_output=True)
    assert run.returncode in (0, 2), run
    return run.returncode == 2


class Guard(unittest.TestCase):
    def bash(self, mode, allowed, refused):
        for c in allowed:
            with self.subTest(allowed=c):
                self.assertFalse(blocked(mode, "Bash", command=c))
        for c in refused:
            with self.subTest(refused=c):
                self.assertTrue(blocked(mode, "Bash", command=c))

    def test_readonly_bash(self):
        self.bash("readonly",
                  ["git diff HEAD", ".venv/bin/pytest -q", "mypy deep", "make test", "rg docker docs | head -5", "docker ps -a"],
                  ["touch x", "git commit -m x", ".venv/bin/ruff check --fix .", "python3 -c 1", "cat a > b", "docker rm x",
                   "cat data/deep.db"])

    def test_writer_bash(self):
        self.bash("writer .",
                  ["make e2e && .venv/bin/python -m deep --help", "npm --prefix web test", "docker logs x", "mkdir -p deep/agent"],
                  ["docker compose up -d", "docker system prune -f", "/usr/local/bin/docker rm x", "sudo docker stop x",
                   "sh -c 'docker rm x'", "curl --unix-socket /var/run/docker.sock http://x/containers/json",
                   "ssh 192.0.2.1 ls", "git push", "cat ~/.ssh/config", "ls ~/.deep-release", "cp ~/.deep-release/main.json /tmp/x"])

    def test_files(self):
        for mode, path, refused in [
                ("readonly", "deep/main.py", True),
                ("writer .", "deep/agent/a.py", False),
                ("writer .", "/etc/hosts", True),
                ("writer .", ".claude/hooks/team_guard.py", True),
                ("writer .", ".git/config", True),
                ("writer .", ".env", True),
                ("writer .claude/tasks", ".claude/tasks/x-mock.html", False),
                ("writer .claude/tasks", "web/a.vue", True),
                ("tester", "tests/test_a.py", False),
                ("tester", "deep/agent/a.py", True),
                ("tester", "tests/e2e/x.sh", False),
                ("tester", "web/src/a.test.ts", False),
                ("tester", "../tests/x.py", True)]:
            with self.subTest(mode=mode, path=path):
                self.assertEqual(blocked(mode, "Write", file_path=path), refused)

    def test_the_signing_key_is_private(self):
        for mode in ("readonly", "writer .", "tester"):
            for tool in ("Read", "Write", "Edit"):
                with self.subTest(mode=mode, tool=tool):
                    self.assertTrue(blocked(mode, tool, file_path=str(Path.home() / ".deep-release/main.json")))

    def test_broken_input_is_blocked(self):
        run = subprocess.run([sys.executable, str(HOOK), "readonly"], input="{", text=True, capture_output=True)
        self.assertEqual(run.returncode, 2)


if __name__ == "__main__":
    unittest.main()
