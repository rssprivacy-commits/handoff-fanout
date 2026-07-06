import * as assert from "assert";
import {
  DEFAULT_LEDGER_BIN,
  LEDGER_TIMEOUT_MS,
  LedgerDeps,
  LedgerEvent,
  buildAppendArgs,
  contentHash16,
  ledgerAppend,
  resolveLedgerBin,
} from "../src/handoffLedger";

// HF-v2 1b-3 (census "node 写点表"): the extension's two sidecar writes double-write a
// committed-event through `handoff ledger append` by absolute path. These tests pin the
// two invariants that make that safe:
//   * the closed writer identity (--source vscode-extension --writer extension.ts,
//     never "python") + exact argv + HANDOFF_HOME injection + hard bound (timeout),
//   * the FAIL-OPEN iron rule — missing binary, sync spawn throw, async spawn error:
//     all swallowed+logged, never thrown into the ack/host-pid write path.

const EV: LedgerEvent = {
  project: "handoff-fanout",
  task: "sw-w1",
  kind: "ack.reclaim_ack",
  op: "create",
  relpath: "handoff-fanout/ack/sw-w1.reclaim_ack.json",
  contentHash: "0123456789abcdef",
};

interface SpawnCall {
  cmd: string;
  args: string[];
  opts: {
    env: NodeJS.ProcessEnv;
    stdio: "ignore";
    detached: boolean;
    timeout: number;
    killSignal: "SIGKILL";
  };
}

function fakeDeps(overrides?: Partial<LedgerDeps>): {
  deps: LedgerDeps;
  calls: SpawnCall[];
  logs: string[];
  unrefs: number[];
  errorHandlers: Array<(err: Error) => void>;
} {
  const calls: SpawnCall[] = [];
  const logs: string[] = [];
  const unrefs: number[] = [];
  const errorHandlers: Array<(err: Error) => void> = [];
  const deps: LedgerDeps = {
    binPath: () => "/fake/bin/handoff",
    handoffHome: "/fake/home/.claude-handoff",
    spawn: (cmd, args, opts) => {
      calls.push({ cmd, args, opts });
      return {
        unref: () => unrefs.push(1),
        on: (_event, cb) => errorHandlers.push(cb),
      };
    },
    log: (msg) => logs.push(msg),
    ...overrides,
  };
  return { deps, calls, logs, unrefs, errorHandlers };
}

describe("handoffLedger — contentHash16", () => {
  it("mirrors ledger.content_hash16 (sha256 hexdigest[:16])", () => {
    // sha256("x") = 2d711642b726b04401627ca9fbac32f5... — first 16 hex chars.
    assert.strictEqual(contentHash16("x"), "2d711642b726b044");
  });
});

describe("handoffLedger — buildAppendArgs", () => {
  it("claims exactly the closed vscode-extension/extension.ts identity", () => {
    assert.deepStrictEqual(buildAppendArgs(EV), [
      "ledger",
      "append",
      "--project",
      "handoff-fanout",
      "--task",
      "sw-w1",
      "--kind",
      "ack.reclaim_ack",
      "--op",
      "create",
      "--relpath",
      "handoff-fanout/ack/sw-w1.reclaim_ack.json",
      "--source",
      "vscode-extension",
      "--writer",
      "extension.ts",
      "--content-hash",
      "0123456789abcdef",
    ]);
  });
});

describe("handoffLedger — resolveLedgerBin", () => {
  const saved = process.env.HANDOFF_LEDGER_BIN;
  afterEach(() => {
    if (saved === undefined) delete process.env.HANDOFF_LEDGER_BIN;
    else process.env.HANDOFF_LEDGER_BIN = saved;
  });

  it("defaults to the deployed absolute path (same knob as bash)", () => {
    delete process.env.HANDOFF_LEDGER_BIN;
    assert.strictEqual(
      resolveLedgerBin((p) => p === DEFAULT_LEDGER_BIN),
      DEFAULT_LEDGER_BIN,
    );
  });

  it("honors the HANDOFF_LEDGER_BIN override", () => {
    process.env.HANDOFF_LEDGER_BIN = "/opt/other/handoff";
    assert.strictEqual(
      resolveLedgerBin((p) => p === "/opt/other/handoff"),
      "/opt/other/handoff",
    );
  });

  it("returns '' when the candidate is not executable (zero-cost no-op gate)", () => {
    delete process.env.HANDOFF_LEDGER_BIN;
    assert.strictEqual(resolveLedgerBin(() => false), "");
  });
});

describe("handoffLedger — ledgerAppend", () => {
  it("spawns the CLI hard-bounded, detached, with HANDOFF_HOME injected", () => {
    const { deps, calls, unrefs } = fakeDeps();
    ledgerAppend(EV, deps);
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(calls[0].cmd, "/fake/bin/handoff");
    assert.deepStrictEqual(calls[0].args, buildAppendArgs(EV));
    // the event must land in the SAME home the sidecar was written under
    assert.strictEqual(calls[0].opts.env.HANDOFF_HOME, "/fake/home/.claude-handoff");
    assert.strictEqual(calls[0].opts.stdio, "ignore");
    assert.strictEqual(calls[0].opts.detached, true); // outlives closeWindow's host kill
    assert.strictEqual(calls[0].opts.timeout, LEDGER_TIMEOUT_MS); // never unbounded
    assert.strictEqual(calls[0].opts.killSignal, "SIGKILL");
    assert.strictEqual(unrefs.length, 1); // never keeps the host event loop hostage
  });

  it("no-ops (zero spawn) when the CLI is absent — mirror of bash `[ -x ]`", () => {
    const { deps, calls, logs } = fakeDeps({ binPath: () => "" });
    ledgerAppend(EV, deps);
    assert.strictEqual(calls.length, 0);
    assert.deepStrictEqual(logs, []);
  });

  it("fail-open: a synchronous spawn throw is swallowed and logged, never thrown", () => {
    const { deps, logs } = fakeDeps({
      spawn: () => {
        throw new Error("EAGAIN");
      },
    });
    assert.doesNotThrow(() => ledgerAppend(EV, deps));
    assert.strictEqual(logs.length, 1);
    assert.ok(logs[0].includes("fail-open"));
  });

  it("fail-open: the async spawn 'error' event has a listener (logged, not uncaught)", () => {
    const { deps, logs, errorHandlers } = fakeDeps();
    ledgerAppend(EV, deps);
    assert.strictEqual(errorHandlers.length, 1);
    errorHandlers[0](new Error("ENOENT"));
    assert.strictEqual(logs.length, 1);
    assert.ok(logs[0].includes("ENOENT"));
  });
});
