"""Runs the hook commands wired in fix/action.yml against a throwaway repo."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EDITS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def wired_hooks() -> dict:
    """The `settings` JSON block of the action, with its path expression filled in."""
    lines = (ROOT / "fix" / "action.yml").read_text(encoding="utf-8").splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "settings: |"), None)
    if start is None:
        raise AssertionError("fix/action.yml passes no `settings` to claude-code-action")
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        block.append(line)
    text = "\n".join(block).replace("${{ github.action_path }}", (ROOT / "fix").as_posix())
    return json.loads(text)["hooks"]


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=repo, check=True, capture_output=True)


class WiredHooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / ".pm").mkdir()
        (self.repo / ".pm" / "config.yaml").write_text(
            "lifecycle:\n  protected_paths: [infra/*]\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.hooks = wired_hooks()

    def call(self, event: str, tool: str, args: dict) -> subprocess.CompletedProcess:
        (group,) = self.hooks[event]
        (hook,) = group["hooks"]
        payload = {"tool_name": tool, "tool_input": args, "cwd": str(self.repo)}
        return subprocess.run([shutil.which("bash"), "-c", hook["command"]], input=json.dumps(payload),
                              capture_output=True, text=True, cwd=self.repo,
                              env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.repo)})

    def write(self, rel: str) -> subprocess.CompletedProcess:
        return self.call("PreToolUse", "Write", {"file_path": str(self.repo / rel), "content": "x = 1\n"})

    def test_only_the_pre_hook_is_wired(self):
        # A post hook would run lint commands that the pull request branch chooses.
        self.assertEqual(list(self.hooks), ["PreToolUse"])
        self.assertEqual(self.hooks["PreToolUse"][0]["matcher"].split("|"), [*EDITS, "Bash", "PowerShell"])

    def test_protected_edit_only_warns(self):
        result = self.write("infra/main.tf")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", output)
        self.assertIn("SDLC-PATH-001", output["additionalContext"])

    def test_secret_is_denied(self):
        result = self.call("PreToolUse", "Write", {"file_path": str(self.repo / "src/app.py"),
                                                   "content": "key = 'AKIA" + "A" * 16 + "'\n"})
        self.assertIn('"deny"', result.stdout, result.stderr)

    def test_normal_edit_is_allowed(self):
        result = self.write("src/app.py")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_push_to_main_is_denied(self):
        result = self.call("PreToolUse", "Bash", {"command": "git push origin main"})
        self.assertIn('"deny"', result.stdout, result.stderr)

    def test_empty_call_is_allowed(self):
        result = self.call("PreToolUse", "Write", {})
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)


if __name__ == "__main__":
    unittest.main()
