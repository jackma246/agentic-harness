#!/usr/bin/env python3
"""
Triad Validation Gate Runner (Astra / Fable / Neon).

Runs an optional deterministic check first, collects git diff + repo rules + optional
visual media, fans out disjoint review lanes to Codex (Astra), Claude (Fable), and
Antigravity (Neon) in parallel, applies the tie-breaker, and writes a full audit trail.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent
SCHEMA_PATH = Path(__file__).resolve().parent / "gate_verdict.schema.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_DIFF_CHARS = 60_000
MAX_SPEC_CHARS = 16_000

LANE_META = {
    "astra": {
        "name": "Astra 6.2 (Codex)",
        "lane": "correctness",
        "rubric": (
            "You own the CORRECTNESS & ADVERSARIAL lane ONLY. "
            "Hunt for concrete logic bugs, race conditions, state corruption, security issues, "
            "broken error handling, edge cases, and performance regressions. "
            "SEMI-FORMAL PROOF REQUIREMENT (keep false-positive rate <10%): "
            "Before emitting any P0 or P1 finding, you MUST verify and state in the finding: "
            "(1) exact file:line, (2) the concrete precondition/input, and (3) the step-by-step execution trace "
            "proving the failure is reachable in production code. "
            "Never guess or emit speculative 'what-if' bugs, formatting comments, or stylistic preferences as P0/P1. "
            "Use verdict='block' ONLY if you have a proven P0 or P1 bug; 'warn' for P2/nit only; 'pass' if clean."
        ),
    },
    "fable": {
        "name": "Fable (Architecture & Taste Gate)",
        "lane": "architecture_taste",
        "rubric": (
            "You own the ARCHITECTURE & TASTE gate ONLY (Opus handles routine coding). "
            "Evaluate modularity, API ergonomics, naming clarity, maintainability, dead code, "
            "and UX/copy/prompt quality. Do NOT duplicate low-level edge-case hunting unless "
            "it stems from a flawed design. "
            "Use verdict='block' only for serious architectural/taste flaws (P0/P1); "
            "'warn' for minor improvements (P2/nit); 'pass' if clean."
        ),
    },
    "neon": {
        "name": "Neon (Antigravity)",
        "lane": "visual_runtime",
        "rubric": (
            "You own the VISUAL & RUNTIME PARITY lane ONLY. "
            "Inspect every attached screenshot/media asset (if provided) and compare against the "
            "spec, mockups, and repo rules (AGENTS.md / CLAUDE.md). Check for layout glitches, "
            "broken rendering, missing spec requirements, and cross-repo consistency. "
            "Use verdict='block' for broken visuals, missing core spec requirements, or rule violations (P0/P1); "
            "'warn' for polish items (P2/nit); 'pass' if clean."
        ),
    },
}


def run_cmd(cmd: list[str] | str, cwd: Path, shell: bool = False, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=shell,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def collect_git_context(repo: Path, base: str | None) -> tuple[str, list[str]]:
    if base:
        diff_res = run_cmd(["git", "diff", f"{base}...HEAD"], cwd=repo)
        files_res = run_cmd(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=repo)
    else:
        diff_res = run_cmd(["git", "diff", "HEAD"], cwd=repo)
        files_res = run_cmd(["git", "diff", "--name-only", "HEAD"], cwd=repo)
        if not diff_res.stdout.strip():
            diff_res = run_cmd(["git", "diff", "--cached"], cwd=repo)
            files_res = run_cmd(["git", "diff", "--cached", "--name-only"], cwd=repo)
    diff = diff_res.stdout
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + f"\n\n... [truncated {len(diff) - MAX_DIFF_CHARS} chars] ..."
    files = [f.strip() for f in files_res.stdout.splitlines() if f.strip()]
    return diff, files


def collect_media(media_paths: list[str], repo: Path) -> list[str]:
    found: list[str] = []
    for raw in media_paths:
        p = Path(raw)
        if not p.is_absolute():
            p = (repo / p).resolve()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            found.append(str(p))
        elif p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in IMAGE_EXTS:
                    found.append(str(child))
    return found[:16]


def read_text_capped(path: Path, cap: int) -> str:
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > cap:
        return text[:cap] + f"\n... [truncated {len(text) - cap} chars]"
    return text


def build_prompt(
    reviewer: str,
    repo: Path,
    changed_files: list[str],
    diff: str,
    rules_text: str,
    spec_text: str,
    media_files: list[str],
) -> str:
    meta = LANE_META[reviewer]
    parts = [
        f"You are {meta['name']} running inside the Triad Validation Gate for repo `{repo.name}` ({repo}).",
        f"Reviewer ID: `{reviewer}` | Lane: `{meta['lane']}`",
        "",
        "RUBRIC:",
        meta["rubric"],
        "",
        "OUTPUT REQUIREMENT:",
        "Return ONLY valid JSON conforming strictly to the provided JSON schema.",
        f'Set "reviewer": "{reviewer}" and "lane": "{meta["lane"]}".',
        "",
    ]
    if rules_text:
        parts.extend(["REPO RULES (AGENTS.md / CLAUDE.md):", rules_text, ""])
    if spec_text:
        parts.extend(["SPEC / TARGET BRIEF:", spec_text, ""])
    if media_files and reviewer == "neon":
        parts.append("MEDIA / SCREENSHOTS TO INSPECT (read every image before judging):")
        for m in media_files:
            parts.append(f"- {m}")
        parts.append("")
    if changed_files:
        parts.append("CHANGED FILES:")
        for f in changed_files:
            parts.append(f"- {f}")
        parts.append("")
    if diff.strip():
        parts.extend(["GIT DIFF:", "```diff", diff, "```", ""])
    else:
        parts.append("No git diff detected; inspect the repository state, spec, and any attached media directly.")
    return "\n".join(parts)


def extract_json(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    if not raw:
        raise ValueError("Empty output")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "structured_output" in parsed and isinstance(parsed["structured_output"], dict):
            return parsed["structured_output"]
        if isinstance(parsed, dict) and "result" in parsed and isinstance(parsed["result"], str):
            return extract_json(parsed["result"])
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        return json.loads(raw[start : end + 1])
    raise ValueError(f"Could not parse JSON from output: {raw[:300]}")


def run_lane(
    reviewer: str,
    prompt: str,
    repo: Path,
    out_dir: Path,
    timeout: int,
    codex_model: str,
    claude_model: str,
    agy_model: str | None,
    dry_run: bool,
) -> dict[str, Any]:
    prompt_file = out_dir / f"{reviewer}.prompt.md"
    log_file = out_dir / f"{reviewer}.log"
    json_file = out_dir / f"{reviewer}.json"
    prompt_file.write_text(prompt, encoding="utf-8")

    meta = LANE_META[reviewer]
    if dry_run:
        res = {
            "reviewer": reviewer,
            "lane": meta["lane"],
            "verdict": "pass",
            "summary": f"[dry-run] Prompt prepared ({len(prompt)} chars); model not invoked.",
            "findings": [],
        }
        json_file.write_text(json.dumps(res, indent=2), encoding="utf-8")
        return res

    schema_text = SCHEMA_PATH.read_text(encoding="utf-8")
    try:
        if reviewer == "astra":
            bin_path = shutil.which("codex")
            if not bin_path:
                raise RuntimeError("codex CLI not found on PATH")
            out_msg = out_dir / "astra.raw.json"
            cmd = [
                bin_path,
                "exec",
                "-C",
                str(repo),
                "-s",
                "read-only",
                "-m",
                codex_model,
                "--output-schema",
                str(SCHEMA_PATH),
                "-o",
                str(out_msg),
                "--skip-git-repo-check",
                "-",
            ]
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
            log_file.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
            raw = out_msg.read_text(encoding="utf-8") if out_msg.is_file() else proc.stdout
            data = extract_json(raw)

        elif reviewer == "fable":
            bin_path = shutil.which("claude")
            if not bin_path:
                raise RuntimeError("claude CLI not found on PATH")
            cmd = [
                bin_path,
                "-p",
                "--model",
                claude_model,
                "--output-format",
                "json",
                "--json-schema",
                schema_text,
                "--tools",
                "Read",
                "--allowedTools",
                "Read",
                "--no-session-persistence",
                "--setting-sources",
                "",
                "--strict-mcp-config",
                "--add-dir",
                str(repo),
            ]
            proc = subprocess.run(cmd, cwd=str(repo), input=prompt, capture_output=True, text=True, timeout=timeout)
            log_file.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
            data = extract_json(proc.stdout)

        elif reviewer == "neon":
            bin_path = shutil.which("agy")
            if not bin_path:
                raise RuntimeError("agy CLI not found on PATH")
            cmd = [
                bin_path,
                "-p",
                "--mode",
                "auto",
                "--sandbox",
                "--output-format",
                "json",
                "--json-schema",
                str(SCHEMA_PATH),
                "--add-dir",
                str(repo),
            ]
            if agy_model:
                cmd.extend(["--model", agy_model])
            cmd.append(prompt)
            proc = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=timeout)
            log_file.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
            data = extract_json(proc.stdout)
        else:
            raise ValueError(f"Unknown reviewer: {reviewer}")

        json_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data

    except Exception as exc:
        err = {
            "reviewer": reviewer,
            "lane": meta["lane"],
            "verdict": "warn",
            "summary": f"Reviewer failed to complete: {exc}",
            "findings": [],
            "error": str(exc),
        }
        json_file.write_text(json.dumps(err, indent=2), encoding="utf-8")
        return err


def compute_combined_verdict(results: list[dict[str, Any]]) -> tuple[str, list[str]]:
    reasons: list[str] = []
    has_warn = False
    for r in results:
        rev = r.get("reviewer", "unknown")
        verdict = r.get("verdict", "warn")
        findings = r.get("findings") or []
        p01 = [f for f in findings if f.get("severity") in {"P0", "P1"}]
        if rev == "astra" and p01:
            reasons.append(f"Astra flagged {len(p01)} P0/P1 correctness issue(s)")
        elif verdict == "block":
            reasons.append(f"{rev.title()} issued a blocking verdict ({r.get('lane')})")
        elif verdict == "warn" or findings:
            has_warn = True
    if reasons:
        return "block", reasons
    return ("warn" if has_warn else "pass"), []


def render_summary_md(
    repo: Path,
    combined: str,
    reasons: list[str],
    check_cmd: str | None,
    results: list[dict[str, Any]],
) -> str:
    lines = [
        f"# Triad Gate - `{repo.name}`",
        "",
        f"- **Combined verdict:** `{combined.upper()}`",
        f"- **Deterministic check:** `{check_cmd or 'skipped'}`",
    ]
    if reasons:
        lines.append("- **Blocking reasons:** " + "; ".join(reasons))
    lines.append("")
    for r in results:
        lines.append(f"## {r.get('reviewer', '?').title()} - `{r.get('lane', '?')}` (`{str(r.get('verdict', '?')).upper()}`)")
        lines.append("")
        lines.append(r.get("summary", ""))
        lines.append("")
        findings = r.get("findings") or []
        if findings:
            for f in findings:
                loc = f"{f['file']}:{f['line']}" if f.get("file") and f.get("line") else (f.get("file") or "general")
                lines.append(f"- **[{f.get('severity')}] {f.get('title')}** (`{loc}`): {f.get('detail')} - *Fix:* {f.get('fix')}")
            lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the Fable + Astra + Neon Triad Validation Gate.")
    ap.add_argument("--repo", default=".", help="Target repository directory")
    ap.add_argument("--base", default=None, help="Git base ref (e.g. main). Defaults to uncommitted diff.")
    ap.add_argument("--check", default=None, help="Deterministic shell check to run first (e.g. 'npm run check')")
    ap.add_argument("--lanes", default="astra,fable,neon", help="Comma-separated lanes: astra,fable,neon")
    ap.add_argument("--spec", default=None, help="Optional spec/plan markdown file")
    ap.add_argument("--media", action="append", default=[], help="Optional screenshot file or directory (repeatable)")
    ap.add_argument(
        "--codex-model",
        "--astra-model",
        dest="codex_model",
        default=os.environ.get("TRIAD_ASTRA_MODEL", os.environ.get("TRIAD_CODEX_MODEL", "gpt-5.6-sol")),
    )
    ap.add_argument(
        "--claude-model",
        "--fable-model",
        dest="claude_model",
        default=os.environ.get("TRIAD_FABLE_MODEL", os.environ.get("TRIAD_CLAUDE_MODEL", "opus")),
    )
    ap.add_argument(
        "--agy-model",
        "--neon-model",
        dest="agy_model",
        default=os.environ.get("TRIAD_NEON_MODEL", os.environ.get("TRIAD_AGY_MODEL")),
    )
    ap.add_argument("--timeout", type=int, default=300, help="Per-reviewer timeout in seconds")
    ap.add_argument("--dry-run", action="store_true", help="Write prompts & audit folder without invoking CLIs")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"Repo not found: {repo}", file=sys.stderr)
        return 1

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = repo / ".triad-gate" / ts
    out_dir.mkdir(parents=True, exist_ok=True)

    # Step 0: Deterministic gate
    if args.check:
        print(f"[0/2] Running deterministic check: {args.check}")
        chk = run_cmd(args.check, cwd=repo, shell=True, timeout=600)
        (out_dir / "deterministic-check.log").write_text(chk.stdout + "\n" + chk.stderr, encoding="utf-8")
        if chk.returncode != 0:
            print(f"Deterministic check FAILED (exit {chk.returncode}). Skipping model gates.")
            print(f"Audit log: {out_dir / 'deterministic-check.log'}")
            return 1
        print("[0/2] Deterministic check PASSED.")

    diff, changed_files = collect_git_context(repo, args.base)
    rules_text = read_text_capped(repo / "AGENTS.md", 8000) or read_text_capped(repo / "CLAUDE.md", 8000)
    spec_text = read_text_capped(Path(args.spec).resolve(), MAX_SPEC_CHARS) if args.spec else ""
    media_files = collect_media(args.media, repo)

    lanes = [x.strip().lower() for x in args.lanes.split(",") if x.strip()]
    for lane in lanes:
        if lane not in LANE_META:
            print(f"Unknown lane '{lane}'. Valid: astra, fable, neon", file=sys.stderr)
            return 1

    print(f"[1/2] Dispatching {len(lanes)} gate(s) in parallel: {', '.join(lanes)} (dry_run={args.dry_run})")
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(lanes)) as pool:
        futs = {}
        for rev in lanes:
            prompt = build_prompt(rev, repo, changed_files, diff, rules_text, spec_text, media_files)
            futs[pool.submit(
                run_lane,
                rev,
                prompt,
                repo,
                out_dir,
                args.timeout,
                args.codex_model,
                args.claude_model,
                args.agy_model,
                args.dry_run,
            )] = rev
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: lanes.index(r.get("reviewer", lanes[0])) if r.get("reviewer") in lanes else 99)
    combined, reasons = compute_combined_verdict(results)

    payload = {
        "repo": str(repo),
        "timestamp": ts,
        "base": args.base,
        "check": args.check,
        "changed_files": changed_files,
        "media": media_files,
        "verdict": combined,
        "blocking_reasons": reasons,
        "results": results,
    }
    (out_dir / "verdict.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    summary_md = render_summary_md(repo, combined, reasons, args.check, results)
    (out_dir / "summary.md").write_text(summary_md, encoding="utf-8")

    print(f"[2/2] Triad Gate verdict: {combined.upper()}")
    if reasons:
        for reason in reasons:
            print(f"  - BLOCK: {reason}")
    print(f"Audit trail: {out_dir}")
    return 2 if combined == "block" else 0


if __name__ == "__main__":
    raise SystemExit(main())
