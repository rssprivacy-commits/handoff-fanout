"""E-batch baton convergence — intent-preserved end-to-end behaviour tests (design §5).

The E-batch converged the coordinator baton (``templates.build_handoff_md``) from ~300 lines
of mechanical-bash + rationale-prose down to responsibility-descriptions + PROTOCOL pointers.
"改了模板" is NOT the acceptance bar — the acceptance bar (design §5, the dual-brain三脑收敛
requirement) is that the CONVERGED baton, fed through the real dump / precheck / audit-close /
§0 machinery, still (a) passes every gate the pre-convergence baton passed, (b) carries every
functional anchor, and (c) still MAKES THE GATES BITE on the failure paths — i.e. the intent
did not leak out with the prose.

Because the gates read sidecar JSON + env (never the baton md — PROTOCOL §13.1 / design §1.2),
convergence of the md text is by-construction gate-neutral; these tests PROVE that empirically
rather than assert it, and add anti-Goodhart responsibility-line assertions (design §5.1) so a
future "hollow out the section but keep the token" edit is caught deterministically.

Coverage:
  1. generator integration       — real ``handoff dump --status active --retro-evidence`` on the
                                    converged template → gate passes (.uri published) + baton
                                    carries the full functional-anchor set.
  2. anti-Goodhart (§5.1)         — the three weak proxy tokens (enforce /
                                    no_novel_lesson_attested / owner_ack_token) each keep their
                                    FULL responsibility sentence, not just a substring hit.
  3. behaviour paths             — ≥1 success (dump publishes / heartbeat side-effect /
                                    .done↔.uri transition) + ≥3 failure (§0 FORCED-mismatch stop /
                                    missing-evidence fail-closed / audit-close-no-closure block).
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from handoff_fanout import codex_audit
from handoff_fanout import dump, handoff_precheck, retro_gate, templates

PROJECT = "demo"
TASK = "demo-task"


# ─── fixtures (mirror the consumer-test fixtures so the real CLIs run in isolation) ───


@pytest.fixture
def handoff_home(tmp_path, monkeypatch):
    home = tmp_path / "handoff"
    home.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    for var in (
        "HANDOFF_RETRO_BYPASS",
        "HANDOFF_RETRO_MANDATE",
        "HANDOFF_AUDIT_MANDATE",
        "HANDOFF_CLOSURE_OFF",
        "HANDOFF_SAFE_COMMIT_LOCK",
        "HANDOFF_SAFE_COMMIT_BYPASS",
    ):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    for cmd in (
        ["git", "init", "--quiet", "--initial-branch=main"],
        ["git", "config", "user.email", "t@t.test"],
        ["git", "config", "user.name", "t"],
        ["git", "config", "commit.gpgsign", "false"],
    ):
        subprocess.run(cmd, cwd=ws, check=True)
    (ws / "README.md").write_text("test\n")
    subprocess.run(["git", "add", "README.md"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)
    monkeypatch.chdir(ws)
    return ws


def _p0():
    return {k: {"status": "✅"} for k in handoff_precheck.PHASE0_KEYS}


def _p1():
    return {k: {"status": "✅"} for k in handoff_precheck.PHASE1_KEYS}


def _make_evidence(home, workspace, *, closeout=None, closure=None):
    payload = handoff_precheck.build_evidence(
        task_id=TASK, project=PROJECT, workspace=workspace, phase0=_p0(), phase1=_p1(),
        closeout_obligations=closeout, closure_attestation=closure,
    )
    out = home / PROJECT / "precheck" / f"{TASK}.retro.evidence.json"
    handoff_precheck.write_evidence(payload, out)
    return out


def _run_dump(workspace, ev, *, status="active", coordinator=True):
    argv = ["--task", TASK, "--next", "next brief", "--project", PROJECT,
            "--workspace", str(workspace), "--status", status]
    if ev is not None:
        argv += ["--retro-evidence", str(ev)]
    if coordinator:
        argv.append("--coordinator")
    old = sys.stderr
    sys.stderr = io.StringIO()
    try:
        return dump.main(argv), sys.stderr.getvalue()
    finally:
        sys.stderr = old


def _uri(home):
    return home / PROJECT / "queue" / f"{TASK}.uri"


def _baton(home):
    return home / PROJECT / "queue" / f"{TASK}.md"


def _render_baton(project=PROJECT, task=TASK) -> str:
    return templates.build_handoff_md(
        task=task, project=project, workspace=Path("/tmp/ws"),
        next_brief="do the thing", status="active", tests=None,
        baseline={"git_head": "abc123", "last_3_commits": "abc123 x\n"},
        roadmap_excerpt="(none)", inject_blocks=[],
        handoff_home=Path("/tmp/hh"),
        handoff_md_path=Path("/tmp/hh/demo/queue/demo-task.md"),
    )


# The full functional-anchor set the converged baton MUST still carry (design §2 — every A/B-class
# command + every §0 gate criterion the dispatch/liveness/forced-follow-up machinery depends on).
_FUNCTIONAL_ANCHORS = (
    # §0 上任审计 audit-check bash (session-side gate criterion)
    "§0 上任审计",
    "前任无 retro.evidence.json",
    "next_session_forced_task",
    'if [ -n "$FORCED" ] && [ "$FORCED" != "$TASK" ]; then',
    # §0.5 retrieval-pull
    "§0.5 retrieval-pull",
    "--predecessor-lesson-backref",
    "--predecessor-lesson-backref-file",  # R2: the JSON-array batch form (was dropped, restored)
    "no_novel_lesson_attested",
    ".retrieval-pull-enforce-off",
    # §0.6 closeout / §0.9 closure
    "§0.6 closeout obligations",
    "--closeout-status",
    "§0.9 closure attestation",
    "--closure-evidence",
    # §0.7 backlog / §0.8 window-place executable commands
    "grep -nE \"BACKLOG|DONE|dx territory|owner-gated|parked|待 owner|RESURFACED\"",
    "coord-place-window.py --project demo --self --slot right-half --execute",
    # §第一步 heartbeat liveness touch (A-class — dispatch depends on it running)
    "第一步: 启动 heartbeat",
    "queue/demo-task.heartbeat",  # home-independent tail of the touch target
    "sleep 60",
    "/tmp/heartbeat-demo-task.pid",
    # §第一步.5 timeout iron-law
    "§第一步.5",
    "timeout 300 codex exec",
    # 第二步 baseline
    "第二步: Baseline 验证",
    # §-1 / §-1.5 hand-off commands (B-class — the whole succession depends on these running)
    "handoff precheck",
    "handoff dump",
    "handoff audit-close",
    "--audit-mode full_codex_audit --run-record",
    "codex_unavailable_bypass",
    "follow_up_audit_task_id",
    "owner_ack_token",
)


# ═══ 1. generator integration — real dump on the converged template ═══════════════════════════


def test_converged_baton_dumps_and_gate_passes(handoff_home, workspace):
    """The load-bearing generator test: a real ``handoff dump --status active --retro-evidence``
    against the CONVERGED template still passes the retro gate (→ .uri published) AND the emitted
    baton carries the full functional-anchor set. Gate verdict is sidecar-driven (md-independent),
    so this is the empirical proof that md convergence is gate-neutral."""
    ev = _make_evidence(handoff_home, workspace)
    rc, _ = _run_dump(workspace, ev)
    assert rc == 0
    assert _uri(handoff_home).exists()  # gate passed → baton published for spawn
    assert (handoff_home / PROJECT / "ack" / f"{TASK}.old_ready").exists()

    baton = _baton(handoff_home).read_text()
    missing = [a for a in _FUNCTIONAL_ANCHORS if a not in baton]
    assert not missing, f"converged baton dropped functional anchors: {missing}"


def test_converged_baton_line_count_reduced(handoff_home, workspace):
    """Sanity that convergence actually shrank the baton (design goal ~292→~140). Loose bound —
    the exact number depends on injected blocks; the point is a real, large reduction while the
    anchor set above stays complete."""
    ev = _make_evidence(handoff_home, workspace)
    rc, _ = _run_dump(workspace, ev)
    assert rc == 0
    n = len(_baton(handoff_home).read_text().splitlines())
    assert n < 240, f"baton not meaningfully converged ({n} lines)"


# ═══ 2. anti-Goodhart responsibility-line assertions (design §5.1) ═════════════════════════════
# The 5 legacy consumer tests assert the weak tokens by bare substring — a hollowed-out section
# that kept only the token would pass them (false green). These assert the FULL responsibility
# sentence per token, scoped to its section, so gutting the mechanism is caught.


def _section(md: str, start: str, end: str) -> str:
    i = md.index(start)
    j = md.index(end, i + len(start))
    return md[i:j]


def test_antigoodhart_enforce_keeps_full_responsibility(handoff_home, workspace):
    """`enforce` is not a bare word — the §0.5 section must still state the actual BLOCK behaviour
    (缺回引 且缺 attestation → dump 拒/ERR-RETRY, no artifact) + the roll-out knob + off-switch."""
    ev = _make_evidence(handoff_home, workspace)
    _run_dump(workspace, ev)
    baton = _baton(handoff_home).read_text()
    sec = _section(baton, "§0.5 retrieval-pull", "§0.6 closeout")
    for fragment in (
        "enforce 硬闸",
        "no_novel_lesson_attested",
        "dump 拒",
        "ERR-RETRY",
        "retrieval_pull_enforce_projects",
        ".retrieval-pull-enforce-off",
    ):
        assert fragment in sec, f"retrieval-pull enforce responsibility hollowed: missing {fragment!r}"


def test_antigoodhart_no_novel_lesson_keeps_honest_escape(handoff_home, workspace):
    """`no_novel_lesson_attested` must survive as the ACTIONABLE honest escape (a
    ``--lesson-disposition`` flag that demands a reason), not a bare token — otherwise the
    honest-out that makes the enforce gate humane is gone."""
    ev = _make_evidence(handoff_home, workspace)
    _run_dump(workspace, ev)
    baton = _baton(handoff_home).read_text()
    assert "--lesson-disposition no_novel_lesson_attested" in baton
    # the "must give an honest reason, not a lazy bypass" clause
    assert "禁当偷懒旁路" in baton


def test_antigoodhart_owner_ack_token_keeps_honest_bound(handoff_home, workspace):
    """`owner_ack_token` must keep its honest-bound responsibility clause (防篡改+摩擦 · 非加密),
    scoped to §-1.5 — a hollow token would drop the "this is NOT crypto" honesty that governs how
    the owner-override is trusted."""
    ev = _make_evidence(handoff_home, workspace)
    _run_dump(workspace, ev)
    baton = _baton(handoff_home).read_text()
    sec = _section(baton, "§-1.5 codex 审计门禁", "成功 → launchd")
    assert "owner_ack_token" in sec
    assert "防篡改" in sec
    assert "非加密" in sec


# ═══ 3a. success behaviour paths (side-effects really happen) ══════════════════════════════════


def test_success_heartbeat_touch_instruction_is_executable(handoff_home, workspace):
    """The converged §第一步 still carries an EXECUTABLE liveness-touch: extract the literal
    ``touch <heartbeat>`` the baton emits and run it → the heartbeat file appears exactly where
    watchdog mode 6 scans (queue/<task>.heartbeat). Proves the A-class command's side-effect
    survived convergence (not just that the word 'heartbeat' is present)."""
    ev = _make_evidence(handoff_home, workspace)
    rc, _ = _run_dump(workspace, ev)
    assert rc == 0
    baton = _baton(handoff_home).read_text()
    m = re.search(r"touch (\S+\.heartbeat)", baton)
    assert m, "converged baton lost the executable heartbeat touch command"
    hb_path = Path(m.group(1))
    assert hb_path.name == f"{TASK}.heartbeat"
    assert hb_path.parent.name == "queue"
    # actually run the emitted instruction → real side-effect
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["/bin/sh", "-c", f"touch {hb_path}"], check=True)
    assert hb_path.exists()


def test_success_terminal_transition_done_removes_uri(handoff_home, workspace):
    """Success → terminal: after an active dump publishes the .uri, a ``--status done`` dump
    creates the .done and UNLINKS the .uri (the real .uri↔.done state transition the launcher
    keys off). Behaviour-verify of the dump writer, unchanged by convergence."""
    ev = _make_evidence(handoff_home, workspace)
    rc, _ = _run_dump(workspace, ev)
    assert rc == 0 and _uri(handoff_home).exists()

    rc2, _ = _run_dump(workspace, None, status="done")
    assert rc2 == 0
    assert (handoff_home / PROJECT / "queue" / f"{TASK}.done").exists()
    assert not _uri(handoff_home).exists()


# ═══ 3b. failure behaviour paths (the gates still BITE after the prose was cut) ════════════════


def _extract_section0_bash() -> str:
    """Pull the first ```bash``` block under §0 out of the converged baton (the audit-check the
    session runs at开张). CV-1: assert the block was found so a template edit that dropped the §0
    bash surfaces as a clear failure (crash = fail-closed, but the message names the cause)."""
    baton = _render_baton(project=PROJECT, task=TASK)
    seg = baton[baton.index("## §0 上任审计"):]
    m = re.search(r"```bash\n(.*?)```", seg, re.DOTALL)
    assert m, "§0 lost its bash block — the audit-check is no longer executable"
    return m.group(1)


def _run_section0_bash(block: str, fake_home: Path) -> str:
    """Run the extracted §0 bash under a controlled HOME. TS-2: prepend jq's real dir to PATH
    (matching the skipif's full-PATH ``which``) so a homebrew-only-jq machine does not false-RED
    on a subprocess PATH that lacked it."""
    jq_dir = os.path.dirname(shutil.which("jq") or "/usr/bin/jq")
    r = subprocess.run(
        ["/bin/bash", "-c", block],
        env={"HOME": str(fake_home), "PATH": f"{jq_dir}:/usr/bin:/bin"},
        capture_output=True, text=True, timeout=30,
    )
    return r.stdout + r.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="§0 audit-check bash needs jq")
def test_failure_forced_mismatch_stops_via_section0_bash(tmp_path):
    """Failure ①: FORCED-follow-up mismatch → §0 STOPS. Behaviour-verify by EXTRACTING the §0
    audit-check bash the converged baton emits and RUNNING it against a crafted old_ready whose
    ``next_session_forced_task`` ≠ this task — the block must print the ⛔ stop signal. The paired
    match-case (forced == task) must NOT print it AND must show the happy-path ✅ line (guards
    against a branch-inversion regression). Proves the mechanical §0 check survived the prose cut
    and still halts a coordinator that skipped its owed audit follow-up."""
    block = _extract_section0_bash()
    fake_home = tmp_path / "fake-home"
    ack = fake_home / ".claude-handoff" / PROJECT / "ack"
    precheck = fake_home / ".claude-handoff" / PROJECT / "precheck"
    ack.mkdir(parents=True)
    precheck.mkdir(parents=True)
    # EVID present so the audit passes the first branch, then the FORCED check runs.
    (precheck / f"{TASK}.retro.evidence.json").write_text(
        json.dumps({"head": "abc", "mode": "normal", "phase0": {}, "phase1": {},
                    "next_brief": "x", "evidence_hash": "h"})
    )

    def run_with_forced(forced_task: str) -> str:
        (ack / f"{TASK}.old_ready").write_text(
            json.dumps({"next_session_forced_task": forced_task})
        )
        return _run_section0_bash(block, fake_home)

    # mismatch → §0 emits the stop signal, tells the session to write BLOCKED, not continue roadmap
    out_mismatch = run_with_forced("some-other-forced-task")
    assert "强制 follow-up" in out_mismatch
    assert "BLOCKED" in out_mismatch
    assert "不继续 roadmap" in out_mismatch or "不继续" in out_mismatch
    # match → no stop signal, AND the happy-path ✅ line really fires (anti branch-inversion)
    out_match = run_with_forced(TASK)
    assert "强制 follow-up = " not in out_match
    assert "✅ 前任 retro evidence 在位 — 可推进 task" in out_match


@pytest.mark.skipif(shutil.which("jq") is None, reason="§0 audit-check bash needs jq")
def test_failure_evidence_absent_stops_via_section0_bash(tmp_path):
    """Failure ①b (TS-1 — the EVID-absent else branch): run the extracted §0 bash with NO
    ``precheck/<task>.retro.evidence.json`` present → the else branch must emit the ⛔ stop signal
    naming the missing evidence + the '不代签' (no proxy-signing) instruction. Proves the converged
    §0 covers the missing-predecessor-evidence case, not only the FORCED-mismatch case."""
    block = _extract_section0_bash()
    fake_home = tmp_path / "fake-home"
    ack = fake_home / ".claude-handoff" / PROJECT / "ack"
    ack.mkdir(parents=True)
    # deliberately DO NOT create precheck/<task>.retro.evidence.json → EVID-absent else branch
    (ack / f"{TASK}.old_ready").write_text(json.dumps({"next_session_forced_task": TASK}))

    out = _run_section0_bash(block, fake_home)
    assert "⛔" in out
    assert "前任无 retro.evidence.json" in out
    assert "不代签" in out
    # the happy-path ✅ must NOT fire when evidence is absent (branch is genuinely the else)
    assert "✅ 前任 retro evidence 在位" not in out


def test_failure_missing_evidence_fails_closed(handoff_home, workspace):
    """Failure ②: an active dump whose ``--retro-evidence`` points at a MISSING file → the retro
    gate refuses (nonzero, no .uri). The gate is sidecar-driven, so a converged baton with less
    prose still cannot smuggle a successor past a missing evidence file."""
    missing = handoff_home / PROJECT / "precheck" / "does-not-exist.retro.evidence.json"
    rc, _ = _run_dump(workspace, missing)
    assert rc != 0
    assert not _uri(handoff_home).exists()


def test_failure_tampered_evidence_hash_fails_closed(handoff_home, workspace):
    """Failure ②b: a present-but-tampered evidence (hash no longer matches its canonical form) →
    the gate refuses (nonzero, no .uri). Defence-in-depth companion to the missing-file case."""
    ev = _make_evidence(handoff_home, workspace)
    payload = json.loads(ev.read_text())
    payload["evidence_hash"] = "0" * 64  # break the canonical-hash binding
    ev.write_text(json.dumps(payload))
    rc, _ = _run_dump(workspace, ev)
    assert rc != 0
    assert not _uri(handoff_home).exists()


def test_failure_audit_close_release_no_closure_does_not_complete(handoff_home, workspace, monkeypatch):
    """Failure ③: the 中枢交棒 engine path (audit-close) declaring release=✅ with NO
    --closure-evidence → the inner ship-live closure gate REFUSES (nonzero, no .uri). Proves the
    converged §0.9 guidance backs a gate that still blocks "宣告完成" without a live-evidence
    binding — the intent (声称用户可见交付却无 closure 被拦) did not leak out with the prose."""
    monkeypatch.delenv("HANDOFF_AUDIT_MANDATE", raising=False)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, check=True
    ).stdout.strip()
    argv = ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace),
            "--next", "spawn next", "--audit-mode", "empty_diff_attestation",
            "--status", "active", "--audit-base", head]
    for k in handoff_precheck.PHASE0_KEYS:
        argv += ["--phase0-status", f"{k}=✅"]
    for k in handoff_precheck.PHASE1_KEYS:
        argv += ["--phase1-status", f"{k}=✅"]
    argv += ["--closeout-status", "sedimentation_always=✅", "--closeout-status", "release=✅"]

    old = sys.stderr
    sys.stderr = io.StringIO()
    try:
        rc = codex_audit.main_audit_close(argv)
        err = sys.stderr.getvalue()
    finally:
        sys.stderr = old
    assert rc != 0
    assert not _uri(handoff_home).exists()
    assert "closure-attestation-missing" in err


# ═══ negative control: the gate PASSES when the closure binding IS supplied ════════════════════


def test_control_audit_close_with_closure_completes(handoff_home, workspace, monkeypatch):
    """Paired positive: the SAME audit-close path, given a real closure binding, DOES complete
    (rc 0, .uri published) — proving the failure above is the gate biting, not a broken path."""
    monkeypatch.delenv("HANDOFF_AUDIT_MANDATE", raising=False)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, check=True
    ).stdout.strip()
    argv = ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace),
            "--next", "spawn next", "--audit-mode", "empty_diff_attestation",
            "--status", "active", "--audit-base", head]
    for k in handoff_precheck.PHASE0_KEYS:
        argv += ["--phase0-status", f"{k}=✅"]
    for k in handoff_precheck.PHASE1_KEYS:
        argv += ["--phase1-status", f"{k}=✅"]
    argv += ["--closeout-status", "sedimentation_always=✅", "--closeout-status", "release=✅",
             "--closure-evidence", "login flow=shipped:abc1234::curl /login → 200 + cookie"]

    rc = codex_audit.main_audit_close(argv)
    assert rc == 0
    assert _uri(handoff_home).exists()


# ═══ CV-2: the §13.7 retrieval-pull ENFORCE gate, end-to-end ═══════════════════════════════════
# The §13.7 section this E-batch newly documents backs `dump._run_retrieval_pull_gate`. The gate
# itself is unchanged (and has a dedicated suite in test_retrieval_pull_gate.py), but anchoring one
# end-to-end block↔bite here keeps the §0.5 baton guidance → §13.7 doc → gate wiring proven inside
# the intent-preserved file: an enforce-ON coordinator dump lacking BOTH a backref and the honest
# no_novel_lesson_attested escape is refused; supplying either passes.


def _enforce_config(home):
    (home / "config.json").write_text(
        json.dumps({"retrieval_pull_enforce_projects": [PROJECT]}), encoding="utf-8"
    )


def test_retrieval_pull_enforce_blocks_then_passes(handoff_home, workspace):
    """CV-2: with the project in ``retrieval_pull_enforce_projects`` (no off-switch), a coordinator
    ACTIVE dump whose evidence carries NEITHER ``predecessor_lesson_backref`` NOR a
    ``no_novel_lesson_attested`` disposition is REFUSED (EXIT_RETRY / retrieval-pull-no-backref, no
    .uri) — then the SAME dump with a legal backref passes (rc 0, .uri published)."""
    _enforce_config(handoff_home)

    # (a) no backref, no attestation → blocked
    ev = _make_evidence(handoff_home, workspace)
    rc, err = _run_dump(workspace, ev)
    assert rc == retro_gate.EXIT_RETRY
    assert "retrieval-pull-no-backref" in err
    assert not _uri(handoff_home).exists()

    # (b) supply a legal predecessor-lesson back-reference → passes
    payload = handoff_precheck.build_evidence(
        task_id=TASK, project=PROJECT, workspace=workspace, phase0=_p0(), phase1=_p1(),
        predecessor_lesson_backref=[{"predecessor_lesson": "lesson-x", "disposition": "applied"}],
    )
    handoff_precheck.write_evidence(payload, ev)
    rc2, _ = _run_dump(workspace, ev)
    assert rc2 == 0
    assert _uri(handoff_home).exists()


# ═══ token-set mechanical guard — the complement to hand-maintained _FUNCTIONAL_ANCHORS ═════════
# _FUNCTIONAL_ANCHORS is hand-maintained and therefore fallible — it is exactly what MISSED the
# dropped --predecessor-lesson-backref-file (R2, caught only by the pre-push cross-vendor re-audit).
# This guard removes the human from the loop: it mechanically re-derives EVERY executable token the
# baton emits and asserts a frozen golden set survives. §5.1 (anti-Goodhart) catches "hollow the
# section but keep the token"; this catches "silently delete the whole token".

# Golden REQUIRED set — the COMPLETE mechanical enumeration of the shipped baton's executable
# surface (26 --flags + 5 `handoff` subcommands + the coord-place-window.py script call). Frozen
# on purpose: any future refactor that drops one of these fails here deterministically. Adding a
# NEW token is fine (superset check) — only DELETION is guarded.
_REQUIRED_EXECUTABLE_TOKENS = frozenset(
    {
        # handoff CLI subcommands — the whole succession/audit chain
        "handoff precheck", "handoff dump",
        "handoff audit-run", "handoff audit-disposition", "handoff audit-close",
        # §-1 / §-1.5 retro + audit dump flags
        "--task", "--project", "--workspace", "--next", "--status", "--tests",
        "--retro-evidence", "--mode",
        "--phase0-status", "--phase1-status",
        "--audit-mode", "--run-record", "--run-index", "--bypass-file",
        # §0.5 retrieval-pull flags (incl. the R2-restored batch form)
        "--predecessor-lesson-backref", "--predecessor-lesson-backref-file",
        "--lesson-disposition",
        # §0.6 / §0.9 closeout + closure flags
        "--closeout-status", "--closure-evidence",
        # §0.8 window-placement flags + script call
        "--self", "--slot", "--role", "--worker-index", "--wait", "--execute",
        "coord-place-window.py",
        # §第二步 baseline verify flag
        "--oneline",
    }
)


def test_baton_executable_token_set_complete():
    """Token-set mechanical guard: mechanically extract EVERY executable token from the converged
    baton (`--flags`, `handoff <subcmd>`, the `coord-place-window.py` script call) and assert the
    extracted set is a SUPERSET of the frozen golden `_REQUIRED_EXECUTABLE_TOKENS`. This is the
    machine version of "keep all functional anchors" — the exact method that caught R2 — so a
    future edit that silently deletes any of these tokens fails deterministically, without relying
    on a human to update the hand-maintained anchor list."""
    baton = _render_baton(project=PROJECT, task=TASK)
    flags = set(re.findall(r"--[a-z][a-z0-9-]+", baton))
    subcmds = set(re.findall(r"handoff [a-z][a-z-]+", baton))
    scripts = set(re.findall(r"[a-z-]+\.py", baton))
    extracted = flags | subcmds | scripts

    missing = _REQUIRED_EXECUTABLE_TOKENS - extracted
    assert not missing, f"converged baton silently dropped executable tokens: {sorted(missing)}"
