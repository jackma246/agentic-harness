#!/usr/bin/env python3
"""Tiered local pre-push & worktree-merge validation gate (push-gate).

Zero-dependency Python 3 stdlib CLI designed to run both as a Git pre-push hook
and programmatically from Dispatch (Front Door) before worktree merges and pushes.

Tiers:
  Tier 0 (<2s, blocking):
    - Secret / credential / private-key scan on added diff lines
    - .env / stale .claude/worktrees / >10MB binary guard
    - Diff-scoped AI test-bloat lint (snapshot spam, heavy mock density, raw sleep)
  Tier 1 (fast deterministic, blocking):
    - Auto-detected or .pushgate.json configured typecheck + lint + fast unit/contract tests
  Tier 2 (risk-triggered, cross-family, SHA-cached):
    - Invokes triad-gate (independent model family, Astra correctness lane) ONLY when
      diff touches high-risk paths or changes >400 production lines.
    - Blocks only on proven P0/P1 findings; P2/nit warnings never block.

Caching:
  Passing verdicts are cached in <git-common-dir>/.pushgate-cache.json keyed by
  sha256(gate_version + mode + base_sha + head_sha + diff_tree_hash).

Auditable emergency bypass:
  SKIP_PUSH_GATE=1 PUSH_GATE_REASON="hotfix" git push
  Appends a JSONL record to ~/.local/state/push-gate/bypasses.jsonl.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

GATE_VERSION = "1.0.0"
HOOK_MARKER = "# managed-by: push-gate"
DEFAULT_MAX_PROD_LINES = 400
DEFAULT_MAX_BLOB_BYTES = 10 * 1024 * 1024  # 10 MB

TRIAD_GATE_SCRIPT = Path(os.environ.get("TRIAD_GATE_SCRIPT", str(Path(__file__).resolve().parent / "triad_gate.py")))
STATE_DIR = Path.home() / ".local" / "state" / "push-gate"
BYPASS_LOG = STATE_DIR / "bypasses.jsonl"

DEFAULT_RISK_TOKENS = (
    "auth",
    "guard",
    "security",
    "payment",
    "stripe",
    "billing",
    "money",
    "migration",
    "schema",
    "deploy",
    "hooks",
    "vault",
    "webhook",
    "crypto",
    "ledger",
    "settlement",
    "entitlement",
    "push/",
    "webpush",
)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AWS Access Key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("GitHub Fine-Grained Token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("Anthropic API Key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("OpenAI Project Key", re.compile(r"\bsk-proj-[A-Za-z0-9_-]{20,}\b")),
    ("Stripe Live Secret", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{16,}\b")),
]

TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test|tests|__tests__)/|(?:\.test\.|\.spec\.|_test\.py$|test_[^/]+\.py$|Tests\.swift$|Tests\.cs$)",
    re.IGNORECASE,
)
NON_PROD_FILE_RE = re.compile(
    r"(?:\.md$|\.txt$|\.json$|\.lock$|\.svg$|\.png$|\.jpg$|\.jpeg$|\.webp$|\.gif$|\.pdf$|\.css$|^docs/|^\.agents/)",
    re.IGNORECASE,
)
MOCK_CALL_RE = re.compile(r"\b(?:mock|spyOn|vi\.fn|jest\.fn|MagicMock|patch\()")
SLEEP_CALL_RE = re.compile(r"(?:setTimeout\s*\([^,]+,\s*([0-9_]+)|time\.sleep\s*\(\s*([0-9.]+)|Bun\.sleep\s*\(\s*([0-9_]+))")
SNAPSHOT_RE = re.compile(r"\b(?:toMatchSnapshot|toMatchInlineSnapshot)\s*\(")
FAKE_SECRET_HINT_RE = re.compile(r"(?:example|sample|dummy|fake|test|placeholder|redacted|xxx|0000)", re.IGNORECASE)


def run_cmd(
    cmd: list[str] | str,
    cwd: Path,
    *,
    shell: bool = False,
    timeout: int = 180,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=shell,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=run_env,
    )


def git_out(repo: Path, *args: str) -> tuple[bool, str]:
    proc = run_cmd(["git", "-C", str(repo), *args], cwd=repo, timeout=20)
    return proc.returncode == 0, proc.stdout.strip()


def resolve_git_dirs(repo: Path) -> tuple[Path, Path]:
    ok_top, top = git_out(repo, "rev-parse", "--show-toplevel")
    if not ok_top or not top:
        raise RuntimeError(f"Not a git repository: {repo}")
    ok_common, common = git_out(repo, "rev-parse", "--git-common-dir")
    if not ok_common or not common:
        raise RuntimeError(f"Could not resolve git common dir: {repo}")
    top_path = Path(top).resolve()
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = (top_path / common_path).resolve()
    else:
        common_path = common_path.resolve()
    return top_path, common_path


def load_repo_config(repo: Path) -> dict[str, Any]:
    cfg_path = repo / ".pushgate.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def detect_base_ref(repo: Path, head_ref: str, explicit_base: str | None) -> str | None:
    if explicit_base:
        ok, sha = git_out(repo, "rev-parse", "--verify", explicit_base)
        if ok and sha:
            return sha
    # 1. Upstream tracking branch
    ok, up = git_out(repo, "rev-parse", "--verify", "--abbrev-ref", "@{upstream}")
    if ok and up:
        ok2, sha = git_out(repo, "merge-base", up, head_ref)
        if ok2 and sha:
            return sha
    # 2. origin/main or origin/master or main or master
    for candidate in ("origin/main", "origin/master", "origin/front-door-v3", "main", "master", "front-door-v3"):
        ok, _ = git_out(repo, "rev-parse", "--verify", candidate)
        if ok:
            ok2, sha = git_out(repo, "merge-base", candidate, head_ref)
            if ok2 and sha and sha != head_ref:
                return sha
    # 3. Parent commit
    ok, parent = git_out(repo, "rev-parse", "--verify", f"{head_ref}~1")
    if ok and parent:
        return parent
    return None


def collect_diff_info(repo: Path, base_sha: str | None, head_sha: str) -> dict[str, Any]:
    empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    diff_base = base_sha or empty_tree
    ok_files, files_raw = git_out(repo, "diff", "--name-only", f"{diff_base}..{head_sha}")
    changed_files = [f.strip() for f in files_raw.splitlines() if f.strip()] if ok_files else []

    ok_diff, diff_text = git_out(repo, "diff", "--unified=0", "--no-color", f"{diff_base}..{head_sha}")
    if not ok_diff:
        diff_text = ""

    # Count production changed lines (added + deleted outside tests/docs/assets)
    ok_num, numstat = git_out(repo, "diff", "--numstat", f"{diff_base}..{head_sha}")
    prod_lines = 0
    if ok_num:
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            add_s, del_s, path = parts[0], parts[1], parts[2]
            if add_s == "-" or del_s == "-":
                continue
            if TEST_FILE_RE.search(path) or NON_PROD_FILE_RE.search(path):
                continue
            prod_lines += int(add_s) + int(del_s)

    _, tree_sha = git_out(repo, "rev-parse", f"{head_sha}^{{tree}}")
    return {
        "base_sha": diff_base,
        "head_sha": head_sha,
        "tree_sha": tree_sha,
        "changed_files": changed_files,
        "diff_text": diff_text,
        "prod_lines": prod_lines,
    }


def run_tier0(repo: Path, diff_info: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    blockers: list[str] = []
    warnings: list[str] = []
    changed_files: list[str] = diff_info["changed_files"]
    head_sha: str = diff_info["head_sha"]

    # 1. File path & blob size checks
    max_blob = int(cfg.get("max_blob_bytes", DEFAULT_MAX_BLOB_BYTES))
    for path in changed_files:
        norm = path.replace("\\", "/")
        base_name = os.path.basename(norm)
        if base_name == ".env" or (base_name.startswith(".env.") and not any(
            base_name.endswith(sfx) for sfx in (".example", ".template", ".sample")
        )):
            blockers.append(f"Env file in push delta: {norm}")
        if ".claude/worktrees/" in norm or norm.startswith(".claude/worktrees/"):
            blockers.append(f"Stale worktree path tracked in commit: {norm}")
        ok_sz, sz_s = git_out(repo, "cat-file", "-s", f"{head_sha}:{path}")
        if ok_sz and sz_s.isdigit() and int(sz_s) > max_blob:
            mb = int(sz_s) / (1024 * 1024)
            blockers.append(f"Oversized blob ({mb:.1f} MB > {max_blob // (1024*1024)} MB): {norm}")

    # 2. Parse unified=0 diff for secrets and AI test-bloat signals
    current_file: str | None = None
    test_mocks_added: dict[str, int] = {}
    for line in diff_info["diff_text"].splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        if not current_file:
            continue

        # Secret scan (skip obvious synthetic test placeholders inside test files)
        is_test = bool(TEST_FILE_RE.search(current_file))
        for label, pat in SECRET_PATTERNS:
            if pat.search(added):
                if is_test and FAKE_SECRET_HINT_RE.search(added):
                    continue
                if "push-gate" in current_file or "SECRET_PATTERNS" in added:
                    continue
                blockers.append(f"Potential {label} in {current_file}")

        # Test-hygiene lint on newly added test lines
        if is_test:
            if SNAPSHOT_RE.search(added):
                warnings.append(f"Snapshot assertion added in {current_file} (prefer behavioral assertions)")
            mocks_in_line = len(MOCK_CALL_RE.findall(added))
            if mocks_in_line:
                test_mocks_added[current_file] = test_mocks_added.get(current_file, 0) + mocks_in_line
            m_sleep = SLEEP_CALL_RE.search(added)
            if m_sleep:
                raw_ms = m_sleep.group(1) or m_sleep.group(3)
                raw_s = m_sleep.group(2)
                ms_val = float(raw_ms.replace("_", "")) if raw_ms else (float(raw_s) * 1000.0 if raw_s else 0.0)
                if ms_val >= 1000:
                    warnings.append(
                        f"Wall-clock sleep ({int(ms_val)}ms) added in test {current_file} (inject a clock or short timeout)"
                    )

    for tf, cnt in test_mocks_added.items():
        if cnt >= 8:
            warnings.append(f"Heavy mock additions ({cnt} mock/spy calls) in {tf} (prefer sociable boundary tests)")

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return {
        "tier": 0,
        "ok": len(blockers) == 0,
        "elapsed_ms": elapsed_ms,
        "blockers": blockers,
        "warnings": sorted(set(warnings)),
    }


def detect_tier1_commands(repo: Path, changed_files: list[str], cfg: dict[str, Any]) -> tuple[str, list[str]]:
    if "tier1" in cfg and isinstance(cfg["tier1"], list):
        return cfg.get("stack", "custom"), [str(c) for c in cfg["tier1"]]

    pkg_path = repo / "package.json"
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        except Exception:
            pkg = {}
        scripts = pkg.get("scripts", {}) if isinstance(pkg, dict) else {}
        is_bun = (repo / "bun.lock").is_file() or (repo / "bun.lockb").is_file() or (repo / "bunfig.toml").is_file()
        runner = "bun run" if is_bun else "npm run"
        cmds: list[str] = []
        if "typecheck" in scripts:
            cmds.append(f"{runner} typecheck")
        if "lint" in scripts:
            cmds.append(f"{runner} lint")
        elif "format:check" in scripts:
            cmds.append(f"{runner} format:check")
        # Fast behavioral tests only (skip heavy E2E / build in pre-push)
        if "test:fast" in scripts:
            cmds.append(f"{runner} test:fast")
        elif "test:contracts" in scripts:
            cmds.append(f"{runner} test:contracts")
        elif "test" in scripts and is_bun:
            cmds.append("bun test")
        elif "test" in scripts:
            cmds.append(f"{runner} test")
        return ("bun" if is_bun else "node"), cmds

    if (repo / "pyproject.toml").is_file() or (repo / "requirements.txt").is_file() or any(
        f.endswith(".py") for f in changed_files
    ):
        cmds = []
        py_files = [f for f in changed_files if f.endswith(".py") and (repo / f).is_file()]
        if py_files:
            quoted = " ".join(f'"{f}"' for f in py_files)
            cmds.append(f"python3 -m py_compile {quoted}")
        if shutil.which("ruff") and py_files:
            quoted = " ".join(f'"{f}"' for f in py_files)
            cmds.append(f"ruff check {quoted}")
        # Find a python with pytest (venv first, else system); invoke via `python -m pytest` so cwd is on sys.path
        pytest_cmd: str | None = None
        for cand_py, cand_pt in (
            (repo / ".venv/bin/python", repo / ".venv/bin/pytest"),
            (repo / "venv/bin/python", repo / "venv/bin/pytest"),
        ):
            if cand_py.is_file() and cand_pt.is_file():
                pytest_cmd = f'"{cand_py}" -m pytest -q'
                break
        if not pytest_cmd and shutil.which("pytest"):
            pytest_cmd = "PYTHONPATH=.:src pytest -q"
        elif pytest_cmd:
            pytest_cmd = f"PYTHONPATH=.:src {pytest_cmd}"
        has_tests = (repo / "tests").is_dir() or (repo / "test").is_dir()
        if pytest_cmd and has_tests:
            cmds.append(pytest_cmd)
        elif has_tests:
            # fallback to unittest only if pytest isn't available
            py_exe = str(repo / ".venv/bin/python") if (repo / ".venv/bin/python").is_file() else "python3"
            test_dir = "tests" if (repo / "tests").is_dir() else "test"
            cmds.append(f"{py_exe} -m unittest discover -s {test_dir}")
        return "python", cmds

    if any(p.suffix == ".xcodeproj" or p.name in ("Package.swift", "project.yml") for p in repo.iterdir()):
        return "swift", []
    if (repo / "Assets").is_dir() and (repo / "ProjectSettings").is_dir():
        return "unity", []
    if (repo / "project.godot").is_file():
        return "godot", []
    return "generic", []


def run_tier1(repo: Path, changed_files: list[str], cfg: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    stack, cmds = detect_tier1_commands(repo, changed_files, cfg)
    results: list[dict[str, Any]] = []
    ok_all = True
    for cmd in cmds:
        ct0 = time.monotonic()
        try:
            proc = run_cmd(cmd, cwd=repo, shell=True, timeout=180)
            c_ok = proc.returncode == 0
            tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-12:]
        except subprocess.TimeoutExpired:
            c_ok = False
            tail = [f"Command timed out after 180s: {cmd}"]
        results.append({
            "cmd": cmd,
            "ok": c_ok,
            "elapsed_ms": int((time.monotonic() - ct0) * 1000),
            "tail": tail,
        })
        if not c_ok:
            ok_all = False
            break
    return {
        "tier": 1,
        "stack": stack,
        "ok": ok_all,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "commands": results,
    }


def evaluate_tier2_trigger(diff_info: dict[str, Any], cfg: dict[str, Any]) -> tuple[bool, list[str]]:
    if cfg.get("skip_tier2") is True:
        return False, []
    reasons: list[str] = []
    risk_tokens = tuple(cfg.get("risk_tokens", DEFAULT_RISK_TOKENS))
    max_prod = int(cfg.get("max_prod_lines", DEFAULT_MAX_PROD_LINES))

    risky_files: list[str] = []
    for f in diff_info["changed_files"]:
        if TEST_FILE_RE.search(f) or NON_PROD_FILE_RE.search(f):
            continue
        fl = f.lower()
        if any(tok in fl for tok in risk_tokens):
            risky_files.append(f)

    if risky_files:
        preview = ", ".join(risky_files[:4])
        more = f" (+{len(risky_files) - 4} more)" if len(risky_files) > 4 else ""
        reasons.append(f"high-risk paths: {preview}{more}")
    if diff_info["prod_lines"] > max_prod:
        reasons.append(f"large prod diff: {diff_info['prod_lines']} lines > {max_prod}")
    return len(reasons) > 0, reasons


def run_tier2(repo: Path, diff_info: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    t0 = time.monotonic()
    if not TRIAD_GATE_SCRIPT.is_file():
        return {
            "tier": 2,
            "triggered": True,
            "reasons": reasons,
            "ok": True,
            "skipped": True,
            "summary": f"triad_gate.py not found at {TRIAD_GATE_SCRIPT}; skipped.",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    if not shutil.which("codex"):
        return {
            "tier": 2,
            "triggered": True,
            "reasons": reasons,
            "ok": True,
            "skipped": True,
            "summary": "codex CLI unavailable; skipped cross-family review.",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    cmd = [
        "python3",
        str(TRIAD_GATE_SCRIPT),
        "--repo",
        str(repo),
        "--reviewers",
        "astra",
        "--base",
        diff_info["base_sha"],
        "--timeout",
        "180",
    ]
    try:
        proc = run_cmd(cmd, cwd=repo, timeout=210)
    except subprocess.TimeoutExpired:
        return {
            "tier": 2,
            "triggered": True,
            "reasons": reasons,
            "ok": False,
            "summary": "Tier 2 Astra cross-family review timed out after 210s.",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # Exit 0 = PASS or WARN; Exit 2 = BLOCK
    c_ok = proc.returncode == 0
    tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-20:]
    return {
        "tier": 2,
        "triggered": True,
        "reasons": reasons,
        "ok": c_ok,
        "exit_code": proc.returncode,
        "summary": "Cross-family Astra correctness gate passed." if c_ok else "Cross-family Astra gate BLOCKED (P0/P1 finding).",
        "tail": tail,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def cache_key_for(mode: str, diff_info: dict[str, Any], cfg: dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "v": GATE_VERSION,
            "mode": mode,
            "base": diff_info["base_sha"],
            "head": diff_info["head_sha"],
            "tree": diff_info["tree_sha"],
            "cfg": cfg,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def load_cache(common_dir: Path) -> dict[str, Any]:
    p = common_dir / ".pushgate-cache.json"
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_cache(common_dir: Path, cache: dict[str, Any]) -> None:
    p = common_dir / ".pushgate-cache.json"
    # Bound cache to latest 40 entries
    items = sorted(cache.items(), key=lambda kv: kv[1].get("ts", ""), reverse=True)[:40]
    p.write_text(json.dumps(dict(items), indent=2), encoding="utf-8")


def log_bypass(repo: Path, mode: str, head_sha: str, reason: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _, branch = git_out(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    entry = {
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "repo": str(repo),
        "branch": branch or "HEAD",
        "head": head_sha[:12],
        "mode": mode,
        "reason": reason or "(unspecified)",
    }
    with BYPASS_LOG.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(entry) + "\n")


def cmd_run(args: argparse.Namespace) -> int:
    repo_in = Path(args.repo).resolve()
    try:
        top, common_dir = resolve_git_dirs(repo_in)
    except RuntimeError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"[push-gate] {exc}", file=sys.stderr)
        return 1

    ok_head, head_sha = git_out(top, "rev-parse", "--verify", args.head)
    if not ok_head or not head_sha:
        msg = f"Cannot resolve head ref '{args.head}'"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"[push-gate] {msg}", file=sys.stderr)
        return 1

    # Auditable emergency bypass
    if os.environ.get("SKIP_PUSH_GATE") == "1":
        reason = os.environ.get("PUSH_GATE_REASON", "").strip()
        log_bypass(top, args.mode, head_sha, reason)
        out = {
            "ok": True,
            "bypassed": True,
            "repo": top.name,
            "head": head_sha[:12],
            "reason": reason or "(unspecified)",
            "message": f"Bypassed push-gate (logged to {BYPASS_LOG}).",
        }
        if args.json:
            print(json.dumps(out))
        else:
            print(f"[push-gate] BYPASSED ({top.name}@{head_sha[:8]}): reason='{out['reason']}' logged to {BYPASS_LOG}")
        return 0

    cfg = load_repo_config(top)
    base_sha = detect_base_ref(top, head_sha, args.base)
    diff_info = collect_diff_info(top, base_sha, head_sha)
    ckey = cache_key_for(args.mode, diff_info, cfg)

    cache = load_cache(common_dir)
    if not args.no_cache and ckey in cache and cache[ckey].get("ok") is True:
        cached = cache[ckey]
        res = {
            "ok": True,
            "cached": True,
            "repo": top.name,
            "mode": args.mode,
            "head": head_sha[:12],
            "stack": cached.get("stack", "generic"),
            "tier2_triggered": cached.get("tier2_triggered", False),
            "message": f"Gate cached PASS ({top.name}@{head_sha[:8]}).",
        }
        if args.json:
            print(json.dumps(res))
        else:
            print(f"[push-gate] PASS (cached) {top.name}@{head_sha[:8]} [{res['stack']}]")
        return 0

    t0_res = run_tier0(top, diff_info, cfg)
    if not t0_res["ok"]:
        res = {
            "ok": False,
            "cached": False,
            "repo": top.name,
            "mode": args.mode,
            "head": head_sha[:12],
            "failed_tier": 0,
            "tier0": t0_res,
            "message": f"Tier 0 blocked: {t0_res['blockers'][0]}",
        }
        if args.json:
            print(json.dumps(res))
        else:
            print(f"[push-gate] BLOCKED at Tier 0 ({top.name}@{head_sha[:8]}):", file=sys.stderr)
            for b in t0_res["blockers"]:
                print(f"  - {b}", file=sys.stderr)
        return 1

    t1_res = run_tier1(top, diff_info["changed_files"], cfg)
    if not t1_res["ok"]:
        failed_cmd = next((c for c in t1_res["commands"] if not c["ok"]), None)
        res = {
            "ok": False,
            "cached": False,
            "repo": top.name,
            "mode": args.mode,
            "head": head_sha[:12],
            "stack": t1_res["stack"],
            "failed_tier": 1,
            "tier0": t0_res,
            "tier1": t1_res,
            "message": f"Tier 1 failed: {failed_cmd['cmd'] if failed_cmd else 'check failed'}",
        }
        if args.json:
            print(json.dumps(res))
        else:
            print(f"[push-gate] BLOCKED at Tier 1 ({top.name}@{head_sha[:8]} [{t1_res['stack']}]):", file=sys.stderr)
            if failed_cmd:
                print(f"  Command failed: {failed_cmd['cmd']}", file=sys.stderr)
                for line in failed_cmd["tail"]:
                    print(f"    {line}", file=sys.stderr)
        return 1

    t2_trigger, t2_reasons = evaluate_tier2_trigger(diff_info, cfg)
    if args.skip_tier2:
        t2_res: dict[str, Any] = {"tier": 2, "triggered": t2_trigger, "reasons": t2_reasons, "ok": True, "skipped": True}
    elif t2_trigger:
        t2_res = run_tier2(top, diff_info, t2_reasons)
    else:
        t2_res = {"tier": 2, "triggered": False, "reasons": [], "ok": True}

    if not t2_res["ok"]:
        res = {
            "ok": False,
            "cached": False,
            "repo": top.name,
            "mode": args.mode,
            "head": head_sha[:12],
            "stack": t1_res["stack"],
            "failed_tier": 2,
            "tier0": t0_res,
            "tier1": t1_res,
            "tier2": t2_res,
            "message": t2_res.get("summary", "Tier 2 cross-family gate blocked."),
        }
        if args.json:
            print(json.dumps(res))
        else:
            print(f"[push-gate] BLOCKED at Tier 2 ({top.name}@{head_sha[:8]}): {', '.join(t2_reasons)}", file=sys.stderr)
            for line in t2_res.get("tail", []):
                print(f"  {line}", file=sys.stderr)
        return 1

    # Save passing SHA cache
    cache[ckey] = {
        "ok": True,
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "head": head_sha[:12],
        "mode": args.mode,
        "stack": t1_res["stack"],
        "tier2_triggered": t2_trigger,
        "warnings": t0_res["warnings"],
    }
    save_cache(common_dir, cache)

    res = {
        "ok": True,
        "cached": False,
        "repo": top.name,
        "mode": args.mode,
        "head": head_sha[:12],
        "stack": t1_res["stack"],
        "tier0": t0_res,
        "tier1": t1_res,
        "tier2": t2_res,
        "message": (
            f"Gate PASS ({top.name}@{head_sha[:8]}, {t1_res['stack']}"
            + (", Tier 2 checked" if t2_trigger and not t2_res.get("skipped") else "")
            + ")."
        ),
    }
    if args.json:
        print(json.dumps(res))
    else:
        print(f"[push-gate] PASS {top.name}@{head_sha[:8]} [{t1_res['stack']}] (T0:{t0_res['elapsed_ms']}ms T1:{t1_res['elapsed_ms']}ms)")
        for w in t0_res["warnings"]:
            print(f"  warn: {w}")
        if t2_trigger:
            state = "skipped" if t2_res.get("skipped") else "passed"
            print(f"  tier2 ({state}): {', '.join(t2_reasons)}")
    return 0


def hook_script_body() -> str:
    return f"""#!/usr/bin/env bash
{HOOK_MARKER} v{GATE_VERSION}
# Runs tiered validation gate before pushing. Bypass (logged): SKIP_PUSH_GATE=1 PUSH_GATE_REASON="why" git push
set -euo pipefail

GATE_BIN="${{PUSH_GATE_BIN:-$HOME/.local/bin/push-gate}}"
if [ ! -x "$GATE_BIN" ]; then
  echo "[push-gate] missing $GATE_BIN; allowing push" >&2
  exit 0
fi

ZERO="0000000000000000000000000000000000000000"
RAN=0
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "${{local_sha:-}}" ] && continue
  # Skip branch deletions
  [ "$local_sha" = "$ZERO" ] && continue
  RAN=1
  if [ "$remote_sha" != "$ZERO" ] && git rev-parse --verify -q "$remote_sha" >/dev/null 2>&1; then
    "$GATE_BIN" run --mode push --base "$remote_sha" --head "$local_sha"
  else
    "$GATE_BIN" run --mode push --head "$local_sha"
  fi
done

if [ "$RAN" -eq 0 ]; then
  "$GATE_BIN" run --mode push --head HEAD
fi
"""


def install_hook_in_repo(repo: Path, force: bool = False) -> dict[str, Any]:
    top, common_dir = resolve_git_dirs(repo)
    hooks_dir = common_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    target = hooks_dir / "pre-push"
    if target.exists() and not force:
        existing = target.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER not in existing:
            return {
                "repo": top.name,
                "path": str(top),
                "ok": False,
                "status": "existing-custom-hook",
                "message": f"Custom pre-push hook already exists at {target}; pass --force to replace.",
            }
    target.write_text(hook_script_body(), encoding="utf-8")
    target.chmod(0o755)
    stack, cmds = detect_tier1_commands(top, [], load_repo_config(top))
    return {
        "repo": top.name,
        "path": str(top),
        "ok": True,
        "status": "installed",
        "hook": str(target),
        "stack": stack,
        "tier1_commands": cmds,
    }


def repo_status(repo: Path) -> dict[str, Any]:
    top, common_dir = resolve_git_dirs(repo)
    hook_path = common_dir / "hooks" / "pre-push"
    installed = False
    if hook_path.is_file():
        installed = HOOK_MARKER in hook_path.read_text(encoding="utf-8", errors="replace")
    stack, cmds = detect_tier1_commands(top, [], load_repo_config(top))
    cache = load_cache(common_dir)
    last = max(cache.values(), key=lambda x: x.get("ts", ""), default=None) if cache else None
    return {
        "repo": top.name,
        "path": str(top),
        "installed": installed,
        "stack": stack,
        "tier1_commands": cmds,
        "last_pass": last,
    }


def discover_repos(root: Path) -> list[Path]:
    repos: list[Path] = []
    if not root.is_dir():
        return repos
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if (child / ".git").is_dir():
            ok, cnt = git_out(child, "rev-list", "--count", "HEAD")
            if ok and cnt.isdigit() and int(cnt) > 0:
                repos.append(child)
    return repos


def cmd_install(args: argparse.Namespace) -> int:
    res = install_hook_in_repo(Path(args.repo).resolve(), force=args.force)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"[push-gate] {res['repo']}: {res['status']} ({res.get('stack', '')})")
    return 0 if res["ok"] else 1


def cmd_install_all(args: argparse.Namespace) -> int:
    repos = discover_repos(Path(args.root).expanduser().resolve())
    results = [install_hook_in_repo(r, force=args.force) for r in repos]
    if args.json:
        print(json.dumps({"root": str(args.root), "results": results}, indent=2))
    else:
        for r in results:
            cmds = ", ".join(r.get("tier1_commands", [])) or "(tier0 only)"
            print(f"  {r['repo']:24s} | {r['status']:10s} | {r.get('stack', ''):8s} | {cmds}")
    return 0 if all(r["ok"] for r in results) else 1


def cmd_status(args: argparse.Namespace) -> int:
    if args.all:
        repos = discover_repos(Path(args.root).expanduser().resolve())
        rows = [repo_status(r) for r in repos]
        if args.json:
            print(json.dumps({"repos": rows}, indent=2))
        else:
            for r in rows:
                flag = "installed" if r["installed"] else "missing"
                last = r["last_pass"]["head"] if r["last_pass"] else "-"
                print(f"  {r['repo']:24s} | {flag:9s} | {r['stack']:8s} | last:{last}")
        return 0
    row = repo_status(Path(args.repo).resolve())
    if args.json:
        print(json.dumps(row, indent=2))
    else:
        print(f"{row['repo']}: installed={row['installed']} stack={row['stack']} cmds={row['tier1_commands']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Tiered local pre-push & merge validation gate.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run the validation gate against a commit/diff range.")
    p_run.add_argument("--repo", default=".", help="Repository path (default: cwd)")
    p_run.add_argument("--mode", choices=["push", "merge", "ci"], default="push")
    p_run.add_argument("--base", default=None, help="Base commit/ref for diff")
    p_run.add_argument("--head", default="HEAD", help="Head commit/ref to validate")
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("--no-cache", action="store_true")
    p_run.add_argument("--skip-tier2", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_inst = sub.add_parser("install", help="Install pre-push hook into one repository.")
    p_inst.add_argument("repo", nargs="?", default=".")
    p_inst.add_argument("--force", action="store_true")
    p_inst.add_argument("--json", action="store_true")
    p_inst.set_defaults(func=cmd_install)

    p_all = sub.add_parser("install-all", help="Install pre-push hook across all active repos.")
    p_all.add_argument("--root", default=str(Path.home() / "Documents" / "projects"))
    p_all.add_argument("--force", action="store_true")
    p_all.add_argument("--json", action="store_true")
    p_all.set_defaults(func=cmd_install_all)

    p_stat = sub.add_parser("status", help="Show gate installation and last-pass status.")
    p_stat.add_argument("--repo", default=".")
    p_stat.add_argument("--all", action="store_true")
    p_stat.add_argument("--root", default=str(Path.home() / "Documents" / "projects"))
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=cmd_status)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
