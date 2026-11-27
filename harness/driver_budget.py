#!/usr/bin/env python3
"""Quota-aware multi-driver router across agy (Gemini/Neon), claude (Opus), and codex (GPT/Sol/Astra).

Reads live 5h and 7d usage snapshots from TMPDIR and queries codex app-server if needed,
then recommends which driver should lead based on weekly headroom and task lane.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

TTL_SECONDS = 6 * 3600  # 6h fallback cache for CLI checks (5h/7d windows)

LANE_PREFS: dict[str, list[str]] = {
    "code": ["claude", "codex", "agy"],
    "ui": ["claude", "agy", "codex"],
    "browser": ["agy", "claude", "codex"],
    "multimodal": ["agy", "claude", "codex"],
    "debug": ["codex", "claude", "agy"],
    "review": ["codex", "claude", "agy"],
    "image": ["codex", "agy", "claude"],
    "orchestrate": ["claude", "codex", "agy"],
}

LABELS = {
    "agy": "Neon (agy / Gemini)",
    "claude": "Opus (claude / Claude Code)",
    "codex": "Sol/Astra (codex / GPT)",
}


def clamp(v: float | int | None) -> int | None:
    if v is None:
        return None
    try:
        return max(0, min(100, int(round(float(v)))))
    except Exception:
        return None


def read_json_if_fresh(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        if time.time() - path.stat().st_mtime > TTL_SECONDS:
            return None
        return json.loads(path.read_text())
    except Exception:
        return None


def parse_agy(cache_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = read_json_if_fresh(cache_dir / "agy-statusline-last.json")
    empty = {"five": None, "seven": None, "resets7d": None, "source": "unavailable"}
    if not raw or not isinstance(raw.get("quota"), dict):
        return dict(empty), dict(empty)
    quota = raw["quota"]

    def read_bucket(only_3p: bool) -> dict[str, Any]:
        five: int | None = None
        seven: int | None = None
        resets7d: str | None = None
        for k, val in quota.items():
            if not isinstance(val, dict):
                continue
            kl = k.lower()
            if only_3p and not kl.startswith("3p"):
                continue
            if not only_3p and kl.startswith("3p"):
                continue
            pct = None
            if isinstance(val.get("remaining_fraction"), (int, float)):
                pct = clamp((1.0 - float(val["remaining_fraction"])) * 100.0)
            elif isinstance(val.get("used_percentage"), (int, float)):
                pct = clamp(val["used_percentage"])
            if pct is None:
                continue
            ris = val.get("reset_in_seconds")
            is_short = any(tok in kl for tok in ("5h", "hour", "short", "daily")) or (
                not any(tok in kl for tok in ("week", "7d")) and isinstance(ris, (int, float)) and 0 < ris <= 21600
            )
            if is_short:
                five = max(five, pct) if five is not None else pct
            else:
                if seven is None or pct >= seven:
                    seven = pct
                    resets7d = val.get("reset_time") or resets7d
        return {"five": five, "seven": seven, "resets7d": resets7d, "source": "agy-statusline-last.json"}

    return read_bucket(False), read_bucket(True)


def parse_claude(cache_dir: Path) -> dict[str, Any]:
    raw = read_json_if_fresh(cache_dir / "claude-statusline-last.json")
    if not raw or not isinstance(raw.get("rate_limits"), dict):
        return {"five": None, "seven": None, "resets7d": None, "source": "unavailable"}
    rl = raw["rate_limits"]
    f5 = rl.get("five_hour") if isinstance(rl.get("five_hour"), dict) else {}
    f7 = rl.get("seven_day") if isinstance(rl.get("seven_day"), dict) else {}
    return {
        "five": clamp(f5.get("used_percentage")),
        "seven": clamp(f7.get("used_percentage")),
        "resets7d": str(f7.get("resets_at")) if f7.get("resets_at") else None,
        "source": "claude-statusline-last.json",
    }


def query_codex_live(timeout_s: float = 4.0) -> dict[str, Any]:
    codex_bin = shutil.which("codex") or str(Path.home() / ".local" / "bin" / "codex")
    if not Path(codex_bin).exists():
        return {"five": None, "seven": None, "resets7d": None, "source": "unavailable"}
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert proc.stdin and proc.stdout
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "driver-budget", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
        ]
        for r in reqs:
            proc.stdin.write(json.dumps(r) + "\n")
        proc.stdin.flush()
        deadline = time.time() + timeout_s
        out: dict[str, Any] = {"five": None, "seven": None, "resets7d": None, "source": "codex-app-server"}
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == 2:
                res = msg.get("result") or {}
                rl = res.get("rateLimits") or res.get("rate_limits") or res
                prim = rl.get("primary") or {}
                sec = rl.get("secondary") or {}
                out["five"] = clamp(prim.get("usedPercent") if "usedPercent" in prim else prim.get("used_percent"))
                out["seven"] = clamp(sec.get("usedPercent") if "usedPercent" in sec else sec.get("used_percent"))
                out["resets7d"] = str(sec.get("resetsAt") or sec.get("resets_at") or "") or None
                break
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except Exception:
            proc.kill()
        return out
    except Exception:
        return {"five": None, "seven": None, "resets7d": None, "source": "unavailable"}


def status_band(info: dict[str, Any]) -> str:
    p7 = info.get("seven")
    p5 = info.get("five")
    if (p7 is not None and p7 >= 80) or (p5 is not None and p5 >= 85):
        return "RED"
    if (p7 is not None and p7 >= 60) or (p5 is not None and p5 >= 75):
        return "YELLOW"
    return "GREEN"


def recommend(usage: dict[str, dict[str, Any]], lane: str, exclude: str | None = None) -> dict[str, Any]:
    prefs = LANE_PREFS.get(lane, LANE_PREFS["code"])
    candidates = [d for d in prefs if d != exclude]

    def score(d: str) -> tuple[int, int, int]:
        info = usage[d]
        band_rank = {"GREEN": 0, "YELLOW": 1, "RED": 2}[info["band"]]
        p7 = info["seven"] if info["seven"] is not None else 35  # unknown treated conservatively as 35%
        # For routine code/orchestrate lanes, balance weekly quota first within GREEN
        if lane in ("code", "orchestrate"):
            return (band_rank, p7, prefs.index(d))
        # For specialist lanes (ui, browser, debug, review, image), prefer specialist while GREEN
        return (band_rank, prefs.index(d), p7)

    ordered = sorted(candidates, key=score)
    pick = ordered[0]
    return {
        "lane": lane,
        "recommended": pick,
        "fallback": ordered[1] if len(ordered) > 1 else None,
        "reason": f"{pick} is {usage[pick]['band']} (7d={usage[pick]['seven']}%, 5h={usage[pick]['five']}%)",
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Check 5h/7d quotas across agy, claude, and codex and pick the best driver.")
    ap.add_argument("--lane", default="code", choices=sorted(LANE_PREFS.keys()), help="Task lane to route")
    ap.add_argument("--exclude", choices=["agy", "claude", "codex"], help="Exclude a driver (e.g. current driver on handoff)")
    ap.add_argument("--no-live-codex", action="store_true", help="Skip live codex app-server query")
    ap.add_argument("--json", action="store_true", help="Output JSON")
    args = ap.parse_args()

    cache_dir = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    agy_gemini, agy_3p = parse_agy(cache_dir)
    agy_3p["band"] = status_band(agy_3p)
    usage = {
        "agy": agy_gemini,
        "claude": parse_claude(cache_dir),
        "codex": {"five": None, "seven": None, "resets7d": None, "source": "skipped"}
        if args.no_live_codex
        else query_codex_live(),
    }
    for d in usage:
        usage[d]["band"] = status_band(usage[d])

    rec = recommend(usage, args.lane, args.exclude)
    warning = None
    if agy_3p.get("five") is not None and agy_3p["five"] > 0:
        warning = (
            f"AGY 3P quota moved in the last 5h (5h={agy_3p['five']}%, 7d={agy_3p['seven']}%). "
            "Check for lingering 3P swarm workers in agy and route Claude/Codex via herdr-dispatch instead."
        )
    if args.json:
        print(json.dumps({"usage": usage, "agy_3p": agy_3p, "recommendation": rec, "warning": warning}, indent=2))
        return

    print(f"{'DRIVER':<28} {'5h':>5} {'7d':>5}  {'BAND':<7} SOURCE")
    print("-" * 72)
    for d in ("agy", "claude", "codex"):
        u = usage[d]
        f5 = f"{u['five']}%" if u["five"] is not None else "?"
        f7 = f"{u['seven']}%" if u["seven"] is not None else "?"
        print(f"{LABELS[d]:<28} {f5:>5} {f7:>5}  {u['band']:<7} {u['source']}")
    f5_3p = f"{agy_3p['five']}%" if agy_3p["five"] is not None else "?"
    f7_3p = f"{agy_3p['seven']}%" if agy_3p["seven"] is not None else "?"
    print(f"{'AGY 3P (avoid - use claude)':<28} {f5_3p:>5} {f7_3p:>5}  {agy_3p['band']:<7} {agy_3p['source']}")
    if warning:
        print()
        print(f"WARNING: {warning}")
    print()
    print(f"Recommended for lane={args.lane}: {rec['recommended']} ({rec['reason']})")
    if rec["fallback"]:
        print(f"Fallback: {rec['fallback']}")


if __name__ == "__main__":
    main()
