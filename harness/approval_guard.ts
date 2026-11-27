// Reference implementation of the fail-closed ApprovalGuard pattern.
// Every keystroke sent to an interactive coding-agent session must pass all 7 invariants.
// There is no auto-approve, no approve-all, and no remembered permission rule.

import { createHash } from "node:crypto";

export interface PromptOption {
  index: number;
  label: string;
  selectable: boolean; // false for free-text rows ("Type something.")
}

export interface ParsedPrompt {
  question: string;
  options: PromptOption[];
  cursorIndex: number;
  fingerprint: string;
}

export interface AgentPort {
  status(sessionId: string): Promise<"working" | "blocked" | "idle">;
  readScreen(sessionId: string): Promise<string>;
  parse(screenText: string): ParsedPrompt | null;
  sendKeys(sessionId: string, keys: string[]): Promise<void>;
}

export type GuardRefusal =
  | "action_in_flight"
  | "not_blocked"
  | "unparseable_screen"
  | "fingerprint_mismatch"
  | "label_mismatch"
  | "crosses_free_text_row"
  | "cursor_redraw_failed"
  | "enter_not_confirmed";

export interface GuardOutcome {
  ok: boolean;
  sent: boolean;
  reason?: GuardRefusal;
  currentFingerprint?: string;
}

export function promptFingerprint(normalizedLines: string[]): string {
  return createHash("sha256").update(normalizedLines.join("\n")).digest("hex").slice(0, 16);
}

export class ApprovalGuard {
  private readonly inFlight = new Set<string>();

  constructor(
    private readonly port: AgentPort,
    private readonly opts = {
      cursorTimeoutMs: 1_500,
      confirmTimeoutMs: 5_000,
      pollMs: 100,
      sleep: (ms: number) => new Promise<void>((r) => setTimeout(r, ms)),
      now: () => Date.now(),
    },
  ) {}

  async answer(
    sessionId: string,
    expectedFingerprint: string,
    optionIndex: number,
    expectedLabel: string,
  ): Promise<GuardOutcome> {
    // Rule 1: One action per session at a time.
    if (this.inFlight.has(sessionId)) {
      return { ok: false, sent: false, reason: "action_in_flight" };
    }
    this.inFlight.add(sessionId);
    try {
      // Rule 2: Agent must still be blocked right now.
      if ((await this.port.status(sessionId)) !== "blocked") {
        return { ok: false, sent: false, reason: "not_blocked" };
      }

      // Rule 3: Re-read and parse the visible screen confidently.
      const prompt = this.port.parse(await this.port.readScreen(sessionId));
      if (!prompt) {
        return { ok: false, sent: false, reason: "unparseable_screen" };
      }

      // Rule 4: Normalized text sha256 fingerprint and chosen option label must match.
      if (prompt.fingerprint !== expectedFingerprint) {
        return { ok: false, sent: false, reason: "fingerprint_mismatch", currentFingerprint: prompt.fingerprint };
      }
      const chosen = prompt.options[optionIndex];
      if (!chosen || !chosen.selectable || chosen.label !== expectedLabel) {
        return { ok: false, sent: false, reason: "label_mismatch", currentFingerprint: prompt.fingerprint };
      }

      // Rule 5: Cursor movement may never cross a free-text input row.
      const low = Math.min(prompt.cursorIndex, optionIndex);
      const high = Math.max(prompt.cursorIndex, optionIndex);
      for (let i = low; i <= high; i += 1) {
        if (!prompt.options[i]?.selectable) {
          return { ok: false, sent: false, reason: "crosses_free_text_row", currentFingerprint: prompt.fingerprint };
        }
      }

      // Rule 6: Move cursor and wait until screen confirms cursor landed on target option before Enter.
      if (prompt.cursorIndex !== optionIndex) {
        const key = optionIndex > prompt.cursorIndex ? "Down" : "Up";
        const steps = Math.abs(optionIndex - prompt.cursorIndex);
        await this.port.sendKeys(sessionId, Array.from({ length: steps }, () => key));
        const deadline = this.opts.now() + this.opts.cursorTimeoutMs;
        let aligned = false;
        while (this.opts.now() < deadline) {
          const next = this.port.parse(await this.port.readScreen(sessionId));
          if (next && next.fingerprint === expectedFingerprint && next.cursorIndex === optionIndex) {
            aligned = true;
            break;
          }
          await this.opts.sleep(this.opts.pollMs);
        }
        if (!aligned) {
          return { ok: false, sent: false, reason: "cursor_redraw_failed" };
        }
      }

      // Rule 7: Press Enter and confirm the agent actually left that prompt.
      await this.port.sendKeys(sessionId, ["Enter"]);
      const confirmDeadline = this.opts.now() + this.opts.confirmTimeoutMs;
      while (this.opts.now() < confirmDeadline) {
        if ((await this.port.status(sessionId)) !== "blocked") {
          return { ok: true, sent: true };
        }
        const after = this.port.parse(await this.port.readScreen(sessionId));
        if (!after || after.fingerprint !== expectedFingerprint) {
          return { ok: true, sent: true };
        }
        await this.opts.sleep(this.opts.pollMs);
      }
      return { ok: false, sent: true, reason: "enter_not_confirmed" };
    } finally {
      this.inFlight.delete(sessionId);
    }
  }
}
