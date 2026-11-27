// Drop a Loom embed URL here (e.g. "https://www.loom.com/embed/<id>") to swap the terminal preview for video.
const LOOM_EMBED_URL = "";

const FALLBACK_TELEMETRY = {
  generated_at: "2026-11-26",
  total_commits: 5168,
  commits_90d: 4216,
  active_repos: 13,
  gated_repos: 13,
  dispatch_tests_before: 1432,
  dispatch_tests_after: 1111,
  shipped_products: [
    {
      name: "Dispatch (Local Agent Control Plane)",
      kind: "Systems / Control Plane",
      metrics: "72.9k LOC TypeScript | 1,111 behavioral tests | 13/13 repos gated",
      summary:
        "Local control plane supervising Claude Code, Codex, and Gemini sessions over Unix sockets with ApprovalGuard prompt fingerprinting, hand-rolled RFC 8291/8292 Web Push, offline MLX Whisper dictation, and gated worktree merges.",
      url: "https://github.com/jackma246/agentic-harness",
    },
    {
      name: "Mama It's Me",
      kind: "Live Production AI Commerce",
      metrics: "539 commits | 52.5k LOC | Next.js + Postgres + Stripe + Prodigi",
      summary:
        "Personalized children's picture-book platform turning family photos into consistent characters across 9 illustration styles with dual-provider image generation (OpenAI + Gemini), Stripe checkout, and automated print fulfillment.",
      url: "https://mamaitsme.com",
    },
    {
      name: "Mochitama",
      kind: "Shipped iOS App Store",
      metrics: "2,124 commits | 178.7k LOC | Live on App Store (v1.2+)",
      summary:
        "Native iOS virtual companion app shipped end to end through multi-agent implementation, visual parity reviews, and isolated worktree slices.",
      url: "",
    },
    {
      name: "Job Radar v3",
      kind: "Deterministic AI Pipeline",
      metrics: "4.2k LOC zero-dep Python stdlib | Mechanical fact-checker",
      summary:
        "Multi-ATS ingestion and rubric-scoring pipeline enforcing deterministic filtering before LLM spend, mechanical verification rejecting any number not in the base resume, and headless Chrome 1-page PDF gating.",
      url: "",
    },
    {
      name: "Dip & Sprinkle",
      kind: "Live Production E-Commerce",
      metrics: "297 commits | 35.2k LOC | Public repo",
      summary:
        "Production storefront for a Bay Area cottage-food bakery with custom order workflows and mobile catalog.",
      url: "https://dipsprinkle.com",
    },
  ],
};

const STAGES = {
  plan: {
    title: "01. Written plan contract before code exists",
    body: "Non-trivial tasks hide dozens of silent architectural decisions. Writing a one-screen plan (goal, checkable acceptance criteria, non-goals, and verification command) forces those decisions into the open while changing direction is free, and gives the validation stage an executable contract.",
    failure: "Eliminates silent scope drift, vibes-based review, and work dying when a context window resets.",
    artifact: "Standing instructions (CLAUDE.md / AGENTS.md) + per-slice contract on disk",
  },
  integrate: {
    title: "02. Small reviewable slices in isolated git worktrees",
    body: "Every agent runs in its own linked git worktree so parallel streams never trample the main checkout. Slices are sized to what a reviewer can honestly hold (~300 lines), and live 5h/7d quota routing shifts work across Claude, Codex, and Gemini with clean .agents/HANDOFF.md swaps.",
    failure: "Prevents merge trampling, 5,000-line rubber-stamped diffs, and single-provider rate-limit stalls.",
    artifact: "harness/driver_budget.py + harness/handoff.py",
  },
  validate: {
    title: "03. Tiered pre-push & cross-family validation gate",
    body: "The author context cannot judge its own diff because its memory is saturated with intent. Every push and worktree merge passes Tier 0 (<2s secret/env/worktree/bloat lint) and Tier 1 (typecheck, lint, behavioral tests). High-risk paths or >400 prod lines auto-trigger Tier 2: a fresh reviewer from a different model family bound to semi-formal file:line + execution-trace proof.",
    failure: "Blocks leaked keys, stale worktree commits, red builds, and high-severity logic bugs without creating --no-verify fatigue.",
    artifact: "harness/push_gate.py + harness/triad_gate.py",
  },
  hitl: {
    title: "04. Fail-closed human-in-the-loop control plane",
    body: "Dispatch supervises active agent sessions without auto-approving risky shell actions. ApprovalGuard re-reads the live terminal screen, checks the sha256 fingerprint of the normalized prompt, refuses paths crossing free-text rows, confirms cursor redraw before Enter, and verifies the agent exited the prompt.",
    failure: "Eliminates stale-prompt misclicks, race-condition approvals, and unvalidated worktree merges.",
    artifact: "harness/approval_guard.ts",
  },
};

const INSPECTOR_TABS = {
  "push-gate": {
    title: "Tiered Pre-Push & Worktree-Merge Gate",
    desc: "Runs as a thin .git/hooks/pre-push shim and programmatically inside Dispatch before merging linked worktrees. Passing verdicts are cached per commit SHA + tree hash so retries return in under 50ms.",
    bullets: [
      "Tier 0 (<2s): AWS/GitHub/Stripe/LLM key scan, .env leak block, stale .claude/worktrees block, and diff-scoped test-bloat lint.",
      "Tier 1 (5-25s): Stack auto-detected or .pushgate.json typecheck, linter, and fast behavioral/contract tests.",
      "Tier 2 (risk-triggered): Auto-runs cross-family Astra review only on high-risk paths or >400 prod lines.",
      "Auditable escape hatch: SKIP_PUSH_GATE=1 logs every bypass to ~/.local/state/push-gate/bypasses.jsonl.",
    ],
    file: "harness/push_gate.py",
    code: `def evaluate_tier2_trigger(diff_info, cfg):
    reasons = []
    tokens = tuple(cfg.get("risk_tokens", DEFAULT_RISK_TOKENS))
    max_prod = int(cfg.get("max_prod_lines", 400))

    risky = [
        f for f in diff_info["changed_files"]
        if not TEST_FILE_RE.search(f)
        and not NON_PROD_FILE_RE.search(f)
        and any(tok in f.lower() for tok in tokens)
    ]
    if risky:
        reasons.append(f"high-risk: {', '.join(risky[:3])}")
    if diff_info["prod_lines"] > max_prod:
        n = diff_info["prod_lines"]
        reasons.append(f"large prod diff: {n} > {max_prod}")
    return len(reasons) > 0, reasons`,
  },
  "triad-gate": {
    title: "Cross-Family Disjoint Validation Gate",
    desc: "Prevents circular self-review by pairing an author model with an independent reviewer family and a strict JSON schema. To keep false positives below 10%, P0/P1 blocks require semi-formal proof.",
    bullets: [
      "Disjoint lanes: Astra (Correctness & Adversarial), Fable (Architecture & Taste), Neon (Visual & Runtime Parity).",
      "Semi-formal proof rule: every P0/P1 finding must cite exact file:line, concrete precondition, and step-by-step execution trace.",
      "Hard tie-breaker: P0/P1 blocks automatically; P2/nit logs as non-blocking warnings.",
      "Hard loop cap: maximum 2 automated fix rounds before escalating with saved audit logs.",
    ],
    file: "harness/triad_gate.py",
    code: `"astra": {
    "lane": "correctness",
    "rubric": (
        "You own the CORRECTNESS & ADVERSARIAL lane ONLY. "
        "SEMI-FORMAL PROOF REQUIREMENT (keep false-positive rate <10%): "
        "Before emitting any P0 or P1 finding, state: "
        "(1) exact file:line, (2) concrete precondition/input, and "
        "(3) step-by-step execution trace proving reachability. "
        "Use verdict='block' ONLY for a proven P0/P1 bug."
    ),
}`,
  },
  "approval-guard": {
    title: "Fail-Closed ApprovalGuard (7 Invariants)",
    desc: "Extracted from Dispatch's terminal control plane. Treats interactive agent approval prompts like financial state transitions: never trust stale revision IDs and never auto-approve.",
    bullets: [
      "Serializes actions per session so double-taps cannot race.",
      "Re-reads and re-parses the visible screen; verifies sha256 fingerprint + exact option label.",
      "Refuses any arrow-key path that crosses a free-text input row.",
      "Confirms cursor redraw landed on the chosen row before sending Enter, then verifies prompt exit.",
    ],
    file: "harness/approval_guard.ts",
    code: `// Rule 4: Normalized text sha256 fingerprint and option label must match.
if (prompt.fingerprint !== expectedFingerprint) {
  return { ok: false, sent: false, reason: "fingerprint_mismatch" };
}
// Rule 5: Cursor movement may never cross a free-text input row.
for (let i = Math.min(prompt.cursorIndex, optionIndex);
     i <= Math.max(prompt.cursorIndex, optionIndex); i += 1) {
  if (!prompt.options[i]?.selectable) {
    return { ok: false, sent: false, reason: "crosses_free_text_row" };
  }
}`,
  },
  routing: {
    title: "Live Quota Routing & Deterministic Handoff",
    desc: "Reads live 5-hour and 7-day usage budgets across Claude Code, Codex, and Gemini, routes routine tasks to the lowest-utilization driver, and snapshots git + task state into .agents/HANDOFF.md for instant swaps.",
    bullets: [
      "GREEN (<60% 7d): normal routing; YELLOW (60-79%): reserve for specialist lane; RED (>=80%): immediate handoff.",
      "Standardizes branch, git status, verified work, exact next step, and blockers into one markdown contract.",
      "Zero lost context when switching between UI craft, deep systems debugging, and multimodal visual QA.",
    ],
    file: "harness/driver_budget.py",
    code: `$ driver-budget --lane code
DRIVER                          5h    7d  BAND
Neon (agy / Gemini)             6%    4%  GREEN
Opus (claude / Claude Code)     -     -   GREEN
Sol/Astra (codex / GPT)         0%    -   GREEN

$ handoff write --from agy --goal "Ship push-gate" \\
    --done "Tier 0-2 verified" --next "Run live E2E"`,
  },
};

function renderStage(key) {
  const s = STAGES[key];
  const el = document.getElementById("stage-detail");
  if (!s || !el) return;
  el.innerHTML = `
    <div>
      <h3>${s.title}</h3>
      <p>${s.body}</p>
    </div>
    <div class="detail-meta">
      <div>
        <span class="detail-label">Failure Mode Prevented</span>
        <span>${s.failure}</span>
      </div>
      <div>
        <span class="detail-label">Enforcing Module</span>
        <span class="mono">${s.artifact}</span>
      </div>
    </div>
  `;
}

function renderInspector(key) {
  const item = INSPECTOR_TABS[key];
  const panel = document.getElementById("inspector-panel");
  if (!item || !panel) return;
  const bullets = item.bullets.map((b) => `<li>${b}</li>`).join("");
  const repoUrl = `https://github.com/jackma246/agentic-harness/blob/main/${item.file}`;
  panel.innerHTML = `
    <div class="inspector-info">
      <div>
        <h3>${item.title}</h3>
        <p>${item.desc}</p>
        <ul class="inspector-bullets">${bullets}</ul>
      </div>
      <div>
        <a class="mono" href="${repoUrl}" target="_blank" rel="noreferrer">Read full ${item.file} -></a>
      </div>
    </div>
    <pre class="inspector-code"><code>${item.code.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")}</code></pre>
  `;
}

function hydrateTelemetry(data) {
  const fmt = (n) => Number(n).toLocaleString("en-US");
  const set = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  };
  set("stat-date", data.generated_at);
  set("stat-commits", fmt(data.total_commits));
  set("stat-commits-90d", fmt(data.commits_90d));
  set("stat-repos", fmt(data.active_repos));
  set("stat-repos-2", fmt(data.active_repos));
  set("stat-gated", fmt(data.gated_repos));
  set("stat-tests", fmt(data.dispatch_tests_after));

  const grid = document.getElementById("shipped-grid");
  if (!grid || !Array.isArray(data.shipped_products)) return;
  grid.innerHTML = data.shipped_products
    .map((p) => {
      const link = p.url
        ? `<a class="mono" href="${p.url}" target="_blank" rel="noreferrer">${p.url.replace(/^https?:\/\//, "")} -></a>`
        : `<span class="mono" style="color:var(--muted)">Production / App Store</span>`;
      return `
        <article class="shipped-card">
          <div>
            <div class="shipped-top">
              <h3>${p.name}</h3>
              <span class="shipped-kind">${p.kind}</span>
            </div>
            <div class="shipped-metrics">${p.metrics}</div>
            <p class="shipped-summary" style="margin-top:10px">${p.summary}</p>
          </div>
          <div>${link}</div>
        </article>
      `;
    })
    .join("");
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".stage-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".stage-card").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      renderStage(btn.dataset.stage);
    });
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => {
        b.classList.remove("is-active");
        b.setAttribute("aria-selected", "false");
      });
      btn.classList.add("is-active");
      btn.setAttribute("aria-selected", "true");
      renderInspector(btn.dataset.tab);
    });
  });

  if (LOOM_EMBED_URL) {
    const slot = document.getElementById("walkthrough-player");
    if (slot) {
      slot.innerHTML = `<iframe class="loom-frame" src="${LOOM_EMBED_URL}" allowfullscreen title="3-minute agentic engineering walkthrough"></iframe>`;
    }
  }

  renderStage("plan");
  renderInspector("push-gate");
  hydrateTelemetry(FALLBACK_TELEMETRY);

  fetch("./telemetry.json")
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (data) hydrateTelemetry(data);
    })
    .catch(() => {});
});
