#!/usr/bin/env python3
"""Universal session handoff between agy (Neon), claude (Opus), and codex (Sol/Astra).

Writes a standardized <repo>/.agents/HANDOFF.md and launches (or prints) the target driver
so you can swap orchestrators mid-session in seconds without losing context.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

DRIVER_CMD = {
    "claude": "claude",
    "codex": "codex",
    "agy": "agy",
}


def git_info(cwd: Path) -> tuple[str, str, str]:
    def run(cmd: list[str]) -> str:
        try:
            return subprocess.check_output(cmd, cwd=str(cwd), stderr=subprocess.DEVNULL, text=True).strip()
        except Exception:
            return ""

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"]) or "(not a git repo)"
    status = run(["git", "status", "-s"]) or "(clean)"
    recent = run(["git", "log", "-3", "--oneline"]) or "(no commits)"
    return branch, status, recent


def get_budget(lane: str = "code", exclude: str | None = None) -> dict:
    cmd = ["driver-budget", "--json", "--lane", lane]
    if exclude:
        cmd += ["--exclude", exclude]
    try:
        out = subprocess.check_output(cmd, text=True)
        return json.loads(out)
    except Exception:
        return {"usage": {}, "recommendation": {"recommended": "claude", "fallback": "codex", "reason": "fallback"}}


def cmd_write(args: argparse.Namespace) -> None:
    cwd = Path(args.cwd).resolve()
    handoff_path = cwd / ".agents" / "HANDOFF.md"
    handoff_path.parent.mkdir(parents=True, exist_ok=True)
    branch, status, recent = git_info(cwd)
    budget = get_budget(lane=args.lane, exclude=args.from_driver)
    target = args.to or budget["recommendation"]["recommended"]
    now = dt.datetime.now(dt.timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")

    lines = [
        f"# Session Handoff ({args.from_driver} -> {target})",
        "",
        f"- **Timestamp:** {now}",
        f"- **Repo:** `{cwd}`",
        f"- **Branch:** `{branch}`",
        f"- **From:** `{args.from_driver}` -> **To:** `{target}`",
        "",
        "## Goal & Current State",
        args.goal.strip(),
        "",
        "## Done & Verified",
        args.done.strip(),
        "",
        "## Exact Next Step",
        args.next.strip(),
        "",
        "## Open Decisions / Blockers",
        (args.blockers or "None.").strip(),
        "",
        "## Active Background Work / Cleanup",
        (args.cleanup or "None.").strip(),
        "",
        "## Git Snapshot",
        "```",
        status,
        "```",
        "",
        "Recent commits:",
        "```",
        recent,
        "```",
        "",
    ]
    handoff_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {handoff_path}")
    print(f"Recommended target: {target} ({budget['recommendation'].get('reason', '')})")


def cmd_to(args: argparse.Namespace) -> None:
    cwd = Path(args.cwd).resolve()
    handoff_path = cwd / ".agents" / "HANDOFF.md"
    if not handoff_path.exists():
        print(f"No handoff file at {handoff_path}. Run `handoff write ...` first.", file=sys.stderr)
        sys.exit(1)

    target = args.target
    if target == "auto":
        budget = get_budget(lane=args.lane, exclude=args.from_driver)
        target = budget["recommendation"]["recommended"]
        print(f"Auto-selected driver: {target} ({budget['recommendation'].get('reason', '')})")

    prompt = (
        f"Read {handoff_path} in this repo and continue seamlessly from 'Exact Next Step'. "
        "Do not re-explain the handoff; verify current state if needed and proceed."
    )
    bin_name = DRIVER_CMD[target]
    if target == "claude":
        launch_cmd = [bin_name, prompt]
    elif target == "codex":
        launch_cmd = [bin_name, prompt]
    else:
        launch_cmd = [bin_name, prompt]

    # If inside Herdr, open a new tab in the same repo running the target driver
    if os.environ.get("HERDR_ENV") and shutil.which("herdr"):
        try:
            subprocess.run(
                ["herdr", "tab", "new", "--cwd", str(cwd), "--title", f"{target}-handoff", "--", *launch_cmd],
                check=True,
            )
            print(f"Launched {target} handoff tab in Herdr.")
            return
        except Exception as exc:
            print(f"Could not auto-open Herdr tab ({exc}); run this command manually:", file=sys.stderr)

    quoted = " ".join(json.dumps(x) if " " in x else x for x in launch_cmd)
    print(f"cd {json.dumps(str(cwd))} && {quoted}")


def cmd_status(args: argparse.Namespace) -> None:
    cwd = Path(args.cwd).resolve()
    subprocess.run(["driver-budget", "--lane", args.lane], check=False)
    handoff_path = cwd / ".agents" / "HANDOFF.md"
    print()
    if handoff_path.exists():
        first = handoff_path.read_text(encoding="utf-8").splitlines()[0] if handoff_path.stat().st_size else "(empty)"
        print(f"Handoff file present: {handoff_path} ({first})")
    else:
        print(f"No active handoff file at {handoff_path}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Universal multi-driver session handoff CLI.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show live driver quotas and active handoff state")
    p_st.add_argument("--cwd", default=".")
    p_st.add_argument("--lane", default="code")
    p_st.set_defaults(func=cmd_status)

    p_wr = sub.add_parser("write", help="Write <repo>/.agents/HANDOFF.md")
    p_wr.add_argument("--from", dest="from_driver", required=True, choices=["agy", "claude", "codex"])
    p_wr.add_argument("--to", choices=["agy", "claude", "codex"], help="Optional explicit target driver")
    p_wr.add_argument("--lane", default="code")
    p_wr.add_argument("--cwd", default=".")
    p_wr.add_argument("--goal", required=True)
    p_wr.add_argument("--done", required=True)
    p_wr.add_argument("--next", required=True)
    p_wr.add_argument("--blockers", default="")
    p_wr.add_argument("--cleanup", default="")
    p_wr.set_defaults(func=cmd_write)

    p_to = sub.add_parser("to", help="Launch or print command for the target driver")
    p_to.add_argument("target", choices=["auto", "agy", "claude", "codex"])
    p_to.add_argument("--from", dest="from_driver", choices=["agy", "claude", "codex"])
    p_to.add_argument("--lane", default="code")
    p_to.add_argument("--cwd", default=".")
    p_to.set_defaults(func=cmd_to)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
