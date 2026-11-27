# agentic-harness

Production-hardened primitives for directing multi-agent software engineering loops without shipping AI slop.

Live technical dossier: [jackma246.github.io/agentic-harness](https://jackma246.github.io/agentic-harness/)

## Why this exists

With coding agents, writing code stops being the bottleneck and verification becomes the bottleneck.
Left unchecked, agents inflate test suites with brittle mock-heavy tests ("the Green Mirage") while bypassing architectural review between commits.
This repository packages the exact four lightweight primitives I run daily across 13 active repositories to keep multi-agent output trustworthy.

## Primitives included

| Module | Language | What it solves |
|---|---|---|
| [`harness/push_gate.py`](harness/push_gate.py) | Python 3 stdlib | Tiered local `pre-push` and worktree-merge gate: Tier 0 (<2s secret/key, `.env`, stale worktree, and AI test-bloat lint), Tier 1 (stack auto-detected typecheck/lint/fast tests), risk-triggered Tier 2 cross-family review, commit-SHA caching, and auditable `SKIP_PUSH_GATE=1` bypass logging. |
| [`harness/triad_gate.py`](harness/triad_gate.py) | Python 3 stdlib | Cross-family validation gate (`Astra` correctness vs `Fable` architecture/taste vs `Neon` visual/runtime parity) with a strict JSON schema (`gate_verdict.schema.json`), semi-formal `file:line` + execution-trace proof requirement for P0/P1 blocks, and a 2-round fix cap. |
| [`harness/approval_guard.ts`](harness/approval_guard.ts) | TypeScript | 7-rule fail-closed human-in-the-loop guard for interactive agent terminals: sha256 prompt fingerprinting, cursor-redraw confirmation before Enter, refusal to cross free-text rows, and zero auto-approve. |
| [`harness/driver_budget.py`](harness/driver_budget.py) + [`harness/handoff.py`](harness/handoff.py) | Python 3 stdlib | Live 5h/7d quota-aware multi-driver router across Claude Code, Codex, and Gemini plus deterministic `.agents/HANDOFF.md` context snapshots for mid-session swaps. |

## Quick start

```sh
# Run the behavioral contract test suite (zero dependencies)
python3 -m unittest discover -s tests -v

# Install the thin pre-push shim into a repository (preserves existing post-merge hooks)
python3 harness/push_gate.py install /path/to/repo

# Run the gate manually on HEAD
python3 harness/push_gate.py run --repo /path/to/repo
```

## License

MIT
