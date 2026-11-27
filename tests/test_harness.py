"""Behavioral contract tests for the agentic-harness validation gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUSH_GATE = ROOT / "harness" / "push_gate.py"


class PushGateContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agentic-harness-test-"))
        self.state_home = self.tmp / "home"
        self.state_home.mkdir()
        self.repo = self.tmp / "sample-repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")
        (self.repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "initial")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True)
        return res

    def _run_gate(self, *args: str, env_extra: dict[str, str] | None = None) -> tuple[int, dict]:
        env = os.environ.copy()
        env["HOME"] = str(self.state_home)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["python3", str(PUSH_GATE), *args],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            env=env,
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_install_preserves_existing_post_merge_hook(self) -> None:
        pm = self.repo / ".git" / "hooks" / "post-merge"
        pm.write_text("#!/bin/sh\necho keep-me\n", encoding="utf-8")
        code, data = self._run_gate("install", str(self.repo), "--json")
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(pm.read_text(encoding="utf-8"), "#!/bin/sh\necho keep-me\n")
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-push").is_file())

    def test_clean_commit_passes_and_caches_by_sha(self) -> None:
        (self.repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "noop refactor")

        code1, d1 = self._run_gate("run", "--repo", str(self.repo), "--json")
        self.assertEqual(code1, 0)
        self.assertTrue(d1["ok"])
        self.assertFalse(d1["cached"])

        code2, d2 = self._run_gate("run", "--repo", str(self.repo), "--json")
        self.assertEqual(code2, 0)
        self.assertTrue(d2["ok"])
        self.assertTrue(d2["cached"])

    def test_blocks_secret_keys_and_env_files_at_tier0(self) -> None:
        fake_key = "AKIA" + "1234567890ABCDEF"
        (self.repo / "secret.py").write_text(f"AWS = '{fake_key}'\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "accidental key")

        code, data = self._run_gate("run", "--repo", str(self.repo), "--json")
        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["failed_tier"], 0)
        self.assertTrue(any("AWS Access Key" in b for b in data["tier0"]["blockers"]))

    def test_blocks_tracked_stale_worktrees_at_tier0(self) -> None:
        wt = self.repo / ".claude" / "worktrees" / "agent-stale"
        wt.mkdir(parents=True)
        (wt / "dup.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", "-f", ".claude/worktrees/agent-stale/dup.py")
        self._git("commit", "-q", "-m", "stale worktree")

        code, data = self._run_gate("run", "--repo", str(self.repo), "--json")
        self.assertEqual(code, 1)
        self.assertEqual(data["failed_tier"], 0)

    def test_warns_on_ai_test_bloat_patterns(self) -> None:
        (self.repo / ".pushgate.json").write_text('{"tier1": []}\n', encoding="utf-8")
        tests_dir = self.repo / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_bloat.py").write_text(
            "import time\nfrom unittest.mock import MagicMock\n"
            "def test_sleep_and_mocks():\n"
            "    time.sleep(2.0)\n"
            + "".join(f"    m{i} = MagicMock()\n" for i in range(9))
            + "    assert m0 is not None\n",
            encoding="utf-8",
        )
        self._git("add", ".")
        self._git("commit", "-q", "-m", "add bloated test")

        code, data = self._run_gate("run", "--repo", str(self.repo), "--skip-tier2", "--json")
        self.assertEqual(code, 0)
        warns = " ".join(data["tier0"]["warnings"])
        self.assertIn("Wall-clock sleep", warns)
        self.assertIn("Heavy mock additions", warns)

    def test_escalates_tier2_on_high_risk_paths(self) -> None:
        (self.repo / "auth_guard.py").write_text("def check(tok: str) -> bool:\n    return len(tok) > 8\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "add auth guard")

        code, data = self._run_gate("run", "--repo", str(self.repo), "--skip-tier2", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(data["tier2"]["triggered"])
        self.assertTrue(any("auth_guard.py" in r for r in data["tier2"]["reasons"]))

    def test_auditable_emergency_bypass_logs_jsonl(self) -> None:
        fake_key = "AKIA" + "1234567890ABCDEF"
        (self.repo / "secret.py").write_text(f"AWS = '{fake_key}'\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "hotfix")

        code, data = self._run_gate(
            "run",
            "--repo",
            str(self.repo),
            "--json",
            env_extra={"SKIP_PUSH_GATE": "1", "PUSH_GATE_REASON": "unit-test-bypass"},
        )
        self.assertEqual(code, 0)
        self.assertTrue(data["bypassed"])
        log_file = self.state_home / ".local" / "state" / "push-gate" / "bypasses.jsonl"
        self.assertTrue(log_file.is_file())
        record = json.loads(log_file.read_text(encoding="utf-8").strip().splitlines()[-1])
        self.assertEqual(record["reason"], "unit-test-bypass")


if __name__ == "__main__":
    unittest.main()
