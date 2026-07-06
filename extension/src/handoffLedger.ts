// HF-v2 1b-3: shadow event ledger — node write points → `handoff ledger append`
// (design audits/hf-v2-evolution-design.md v3.3 §3.1 + §4 1b row; census
// docs/ledger-writer-census.md "node 写点表"). The extension's two sidecar writes —
// writeReclaimAck's ack/<task>.reclaim_ack.json + writeHostPid's
// ack/<task>.host_pid.json — double-write a committed-event into
// <HANDOFF_HOME>/<project>/ledger/events.jsonl via the handoff CLI, by ABSOLUTE path
// (the extension host, like launchd, has no handoff console-script on PATH).
//
// 🔴 FAIL-OPEN IRON RULE (mirror of install/auto-continue.sh's ledger_append — the
// design's "账本绝不阻断主流程"): the CLI call is fire-and-forget (never awaited),
// hard-bounded (spawn timeout → SIGKILL), and EVERY failure — missing binary, spawn
// error, hung CLI, ledger_shadow_projects refusal (exit 1) — is swallowed + logged,
// leaving extension behavior byte-identical. The gate lives INSIDE the CLI
// (config.json), so a not-opted-in project's refusal is the expected cheap no-op —
// that gate IS the extension-side kill switch too.
//
// `detached: true` + `unref()`: writeReclaimAck's close_issued ack is written
// IMMEDIATELY before `workbench.action.closeWindow` kills this extension host — a
// non-detached child in the host's process group could die with it and silently drop
// exactly that event. Detaching lets the (millisecond-scale) CLI outlive the window.
// Residual honesty: if the host dies BEFORE the spawn timeout fires AND the CLI hangs
// pathologically, that one child is unbounded — accepted (same class as a missed
// event: verify reports extra → DEGRADED, never a false OK).
import * as crypto from "crypto";

// Mirror of the bash side's HANDOFF_LEDGER_BIN default (census §1.1c) — overridable
// via the SAME env var so one operator knob covers both machine writers.
export const DEFAULT_LEDGER_BIN = "/opt/homebrew/Caskroom/miniforge/base/bin/handoff";
// Mirror of bash HANDOFF_LEDGER_TIMEOUT=10s (census §1.1c "超时上限").
export const LEDGER_TIMEOUT_MS = 10_000;

// The two censused kinds this writer may claim (closed set — adding a kind here means
// updating docs/ledger-writer-census.md "node 写点表" + ledger.py's census mirror).
export type NodeLedgerKind = "ack.reclaim_ack" | "ack.host_pid";

export interface LedgerEvent {
  project: string;
  task: string;
  kind: NodeLedgerKind;
  op: "create" | "update";
  /** sidecar path relative to HANDOFF_HOME, e.g. `<project>/ack/<task>.reclaim_ack.json` */
  relpath: string;
  /** sha256 hexdigest[:16] of the exact bytes written (ledger.content_hash16 mirror) */
  contentHash: string;
}

// Injected effects so the emit path is unit-testable without a real CLI/process.
export interface LedgerDeps {
  /** Absolute CLI path, or "" when absent/non-executable (zero-cost no-op gate). */
  binPath: () => string;
  /** HANDOFF_HOME to inject — MUST be the same root the sidecar was written under. */
  handoffHome: string;
  spawn: (
    cmd: string,
    args: string[],
    opts: {
      env: NodeJS.ProcessEnv;
      stdio: "ignore";
      detached: boolean;
      timeout: number;
      killSignal: "SIGKILL";
    },
  ) => { unref: () => void; on: (event: "error", cb: (err: Error) => void) => void };
  log: (msg: string) => void;
}

/** First 16 hex chars of sha256(data) — MUST mirror ledger.content_hash16. */
export function contentHash16(data: string | Buffer): string {
  return crypto.createHash("sha256").update(data).digest("hex").slice(0, 16);
}

/**
 * Resolve the handoff CLI: env override (same knob as bash) else the deployed
 * default; "" when the candidate is not executable — mirroring bash's
 * `[ -x "$HANDOFF_LEDGER_BIN" ] || return 0` so a machine without the CLI pays
 * (almost) nothing per write.
 */
export function resolveLedgerBin(isExecutable: (p: string) => boolean): string {
  const bin = process.env.HANDOFF_LEDGER_BIN || DEFAULT_LEDGER_BIN;
  return isExecutable(bin) ? bin : "";
}

/**
 * The exact `handoff ledger append` argv — --source/--writer claim the CLOSED
 * whitelist identity ledger.py reserves for this writer (never "python": the
 * anti-forgery invariant, same posture as bash-launcher/auto-continue.sh).
 */
export function buildAppendArgs(ev: LedgerEvent): string[] {
  return [
    "ledger",
    "append",
    "--project",
    ev.project,
    "--task",
    ev.task,
    "--kind",
    ev.kind,
    "--op",
    ev.op,
    "--relpath",
    ev.relpath,
    "--source",
    "vscode-extension",
    "--writer",
    "extension.ts",
    "--content-hash",
    ev.contentHash,
  ];
}

/**
 * Fire-and-forget committed-event emission (call ONLY after the sidecar write it
 * records has already succeeded — record facts, never intent). Never throws.
 */
export function ledgerAppend(ev: LedgerEvent, deps: LedgerDeps): void {
  try {
    const bin = deps.binPath();
    if (!bin) {
      return; // CLI absent → zero-cost no-op (the fail-open gate, mirror of bash `[ -x ]`)
    }
    const child = deps.spawn(bin, buildAppendArgs(ev), {
      // HANDOFF_HOME injected explicitly so the event lands in the SAME home the
      // sidecar lives in, regardless of the extension host's inherited env (the CLI's
      // config default would otherwise be ~/.handoff, a DIFFERENT root).
      env: { ...process.env, HANDOFF_HOME: deps.handoffHome },
      stdio: "ignore",
      detached: true,
      timeout: LEDGER_TIMEOUT_MS,
      killSignal: "SIGKILL",
    });
    // A spawn-time failure (ENOENT/EPERM) is delivered as an 'error' EVENT — without a
    // listener it becomes an uncaught exception in the host. Listening + logging IS the
    // fail-open boundary for the async leg.
    child.on("error", (err) => {
      deps.log(`[handoff-helper] ledger append spawn error (fail-open): ${String(err)}`);
    });
    child.unref();
  } catch (err) {
    deps.log(`[handoff-helper] ledger append failed (fail-open): ${String(err)}`);
  }
}
