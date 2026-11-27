#!/usr/bin/env python3
"""Collect sanitized commit and test telemetry across local repositories for docs/telemetry.json."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else ""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path.home() / "Documents" / "projects"))
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "docs" / "telemetry.json"))
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    since_90 = (dt.date.today() - dt.timedelta(days=90)).isoformat()

    total_commits = 0
    commits_90d = 0
    active_repos = 0
    gated_repos = 0

    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if not (child / ".git").is_dir():
            continue
        if child.name == "agentic-harness":
            continue
        c_all_s = git(child, "rev-list", "--count", "HEAD")
        if not c_all_s.isdigit() or int(c_all_s) == 0:
            continue
        c_all = int(c_all_s)
        c_90_s = git(child, "rev-list", "--count", f"--since={since_90}", "HEAD")
        c_90 = int(c_90_s) if c_90_s.isdigit() else 0
        total_commits += c_all
        commits_90d += c_90
        active_repos += 1
        hook = child / ".git" / "hooks" / "pre-push"
        if hook.is_file() and "managed-by: push-gate" in hook.read_text(encoding="utf-8", errors="replace"):
            gated_repos += 1

    payload = {
        "generated_at": dt.date.today().isoformat(),
        "total_commits": total_commits,
        "commits_90d": commits_90d,
        "active_repos": active_repos,
        "gated_repos": gated_repos,
        "dispatch_tests_before": 1432,
        "dispatch_tests_after": 1111,
        "dispatch_assertions_before": 652459,
        "dispatch_assertions_after": 4667,
        "dispatch_files_before": 96,
        "dispatch_files_after": 68,
        "shipped_products": [
            {
                "name": "Dispatch (Local Agent Control Plane)",
                "kind": "Systems / Control Plane",
                "metrics": "72.9k LOC TypeScript | 1,111 behavioral tests | 13/13 repos gated",
                "summary": "Local control plane supervising Claude Code, Codex, and Gemini sessions over Unix sockets with ApprovalGuard prompt fingerprinting, hand-rolled RFC 8291/8292 Web Push, offline MLX Whisper dictation, and gated worktree merges.",
                "url": "https://github.com/jackma246/agentic-harness",
            },
            {
                "name": "Mama It's Me",
                "kind": "Live Production AI Commerce",
                "metrics": "539 commits | 52.5k LOC | Next.js + Postgres + Stripe + Prodigi",
                "summary": "Personalized children's picture-book platform turning family photos into consistent characters across 9 illustration styles with dual-provider image generation (OpenAI + Gemini), Stripe checkout, and automated print fulfillment.",
                "url": "https://mamaitsme.com",
            },
            {
                "name": "Mochitama",
                "kind": "Shipped iOS App Store",
                "metrics": "2,124 commits | 178.7k LOC | Live on App Store (v1.2+)",
                "summary": "Native iOS virtual companion app shipped end to end through multi-agent implementation, visual parity reviews, and isolated worktree slices.",
                "url": "",
            },
            {
                "name": "Job Radar v3",
                "kind": "Deterministic AI Pipeline",
                "metrics": "4.2k LOC zero-dep Python stdlib | Mechanical fact-checker",
                "summary": "Multi-ATS ingestion and rubric-scoring pipeline enforcing deterministic filtering before LLM spend, mechanical verification rejecting any number not in the base resume, and headless Chrome 1-page PDF gating.",
                "url": "",
            },
            {
                "name": "Dip & Sprinkle",
                "kind": "Live Production E-Commerce",
                "metrics": "297 commits | 35.2k LOC | Public repo",
                "summary": "Production storefront for a Bay Area cottage-food bakery with custom order workflows and mobile catalog.",
                "url": "https://dipsprinkle.com",
            },
        ],
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out}: {total_commits} commits ({commits_90d} in 90d), {gated_repos}/{active_repos} repos gated.")


if __name__ == "__main__":
    main()
