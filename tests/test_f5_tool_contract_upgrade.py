"""F5 tool-contract upgrade — two backward-compatible, purely-additive CLI
conveniences (owner-adopted candidates 1 + 2 from
``dharmaxis/project-files/audits/fable5-gov/f-analysis/report.md`` §F5).

Candidate 1 — per-task context cache: ``precheck`` caches its resolved
``(project, workspace)`` pair keyed by ``--task``; ``audit-run`` /
``audit-disposition`` / ``audit-close`` (via the shared
``codex_audit._resolve_project_workspace``) consult it ONLY when the caller
omits BOTH ``--project`` and ``--workspace``, so a chained
precheck -> audit-run -> audit-disposition -> audit-close invocation for the
SAME ``--task`` need not repeat the triple on every command. An explicit
``--project``/``--workspace`` always wins; no cache (or a stale one) falls
straight through to the pre-existing cwd-default resolution, unchanged.

Candidate 2 — ``audit-disposition --dispositions-file <json array>``: batch
submission of many findings' dispositions in one call, reusing the EXACT same
per-entry shape validator (``validate_disposition_shape``) and atomic
per-task lock the single-flag path uses (via
``codex_audit.append_dispositions_batch``).
"""

from __future__ import annotations

import json
import multiprocessing
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from handoff_fanout import atomic, codex_audit, handoff_precheck

PROJECT = "demo"
TASK = "demo-task"


# ─── fixtures (mirrors tests/test_codex_audit_phase_a.py / tests/test_retro.py) ──


@pytest.fixture
def handoff_home(tmp_path, monkeypatch):
    home = tmp_path / "handoff"
    home.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    monkeypatch.delenv("HANDOFF_RETRO_BYPASS", raising=False)
    monkeypatch.delenv("HANDOFF_RETRO_MANDATE", raising=False)
    monkeypatch.delenv("HANDOFF_SAFE_COMMIT_LOCK", raising=False)
    monkeypatch.delenv("HANDOFF_SAFE_COMMIT_BYPASS", raising=False)
    # v5 (R5 external audit, Finding 3.3d): this whole module's "session-
    # inconclusive" (unknown-bucket) tests rely on CLAUDE_CODE_SESSION_ID being
    # ABSENT unless a test explicitly monkeypatch.setenv's it. That is NOT a safe
    # assumption about the ambient pytest environment — this very test suite is
    # routinely run from INSIDE a real Claude Code session (this repo's own dev
    # loop does exactly that), which DOES set a real CLAUDE_CODE_SESSION_ID in the
    # subprocess env `pytest` inherits. Without this explicit delenv, every test
    # in this module that doesn't set its own session id would silently exercise
    # the "own" bucket instead of the documented "unknown" bucket whenever run
    # that way — by coincidence none of the current TTL values made that swap
    # visible as a test failure, but it made the tests' own documentation (and
    # intent) false in exactly the conditions under which they are often run.
    # Explicitly clearing it here makes "unknown bucket" tests deterministic
    # regardless of the ambient environment they happen to run in.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    return home


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=ws, check=True)
    (ws / "README.md").write_text("test\n")
    subprocess.run(["git", "add", "README.md"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)
    monkeypatch.chdir(ws)
    return ws


def _head(ws):
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True, check=True
    ).stdout.strip()


def _findings_file(tmp_path, head, fid="F1"):
    findings = {
        "run_index": 1,
        "input_commit": head,
        "original_findings": [{"id": fid, "severity": "P1", "title": "t", "evidence": "e"}],
        "verdict": "fail",
    }
    ffile = tmp_path / f"codex-out-{fid}.json"
    ffile.write_text(json.dumps(findings))
    return ffile


def _fixed_disposition(fid="F1", fh_char="a"):
    return {
        "finding_id": fid,
        "finding_hash": "sha256:" + fh_char * 64,
        "original_severity": "P0",
        "disposition": "fixed",
        "fix_commit": "d" * 40,
    }


def _write_context_worker(home_str: str, task: str, project: str, workspace_str: str) -> None:
    """Module-level (picklable-for-``spawn``) worker: a genuinely SEPARATE OS process
    that calls ``write_task_context`` — used to prove the write-side lock added per
    reviewer feedback holds up under REAL cross-process concurrency, not just
    same-process sequential calls (``atomic.acquire_dir_lock``'s own docs note
    same-process multi-THREAD acquisition of one path is explicitly unsupported —
    it mis-detects as re-entrant — so a meaningful concurrency test needs real
    processes)."""
    import os
    from pathlib import Path

    os.environ["HANDOFF_HOME"] = home_str
    from handoff_fanout import handoff_precheck as _hp

    _hp.write_task_context(task, project, Path(workspace_str))


# ─── Candidate 1: per-task context cache — library level ────────────────────


def test_write_and_load_task_context_roundtrip(handoff_home, workspace):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_load_task_context_absent_returns_none(handoff_home):
    assert handoff_precheck.load_task_context(TASK) is None


def test_load_task_context_stale_workspace_returns_none(handoff_home, tmp_path):
    ghost = tmp_path / "ghost-ws"
    ghost.mkdir()
    handoff_precheck.write_task_context(TASK, PROJECT, ghost)
    ghost.rmdir()
    assert handoff_precheck.load_task_context(TASK) is None


def test_load_task_context_corrupt_json_returns_none(handoff_home):
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json")
    assert handoff_precheck.load_task_context(TASK) is None


def test_load_task_context_bad_project_slug_returns_none(handoff_home, workspace):
    # a corrupt/tampered cache whose OWN "project" field doesn't match the directory
    # it was found under (or isn't a valid slug) must never resolve — the payload is
    # never trusted over the directory it lives in.
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"project": "../escape", "workspace": str(workspace)}))
    assert handoff_precheck.load_task_context(TASK) is None


def test_write_task_context_stores_under_own_project_dir(handoff_home, workspace):
    """v2 (post external-review collision fix): the cache lives at
    home/<project>/context/<task>.json — a REAL per-project subdirectory (the same
    convention as precheck_dir/locks_dir), never a project-agnostic top-level file/dir.
    A project directory legitimately existing here is expected (it's the task's OWN
    project), not the "bogus fake project" pollution concern the v1 flat-file design
    was built to dodge."""
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    expected = handoff_home / PROJECT / "context" / f"{TASK}.json"
    assert expected.exists()
    assert handoff_precheck.context_dir(PROJECT) == handoff_home / PROJECT / "context"


# ─── Reviewer follow-up: write-side locking ──────────────────────────────────


def test_write_task_context_acquires_per_task_lock(handoff_home, workspace, monkeypatch):
    """Proves the write path is actually WIRED to the lock (not decorative): spy on
    ``atomic.acquire_dir_lock`` and assert ``write_task_context`` calls it with the
    expected per-(project, task) lock path BEFORE writing the cache file."""
    calls: list = []
    real_acquire = atomic.acquire_dir_lock

    def spy(lock_path, **kwargs):
        calls.append(lock_path)
        return real_acquire(lock_path, **kwargs)

    monkeypatch.setattr(handoff_precheck.atomic, "acquire_dir_lock", spy)
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    expected_lock = handoff_precheck.locks_dir(PROJECT) / f"{TASK}.context.lock"
    assert calls == [expected_lock]
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_write_task_context_concurrent_processes_no_corruption(handoff_home, tmp_path):
    """Real cross-PROCESS concurrency (not same-process threads — acquire_dir_lock's
    own docs say a second thread on one path mis-detects as re-entrant, so a
    meaningful test needs actual OS processes): two separate processes race
    ``write_task_context`` for the IDENTICAL (project, task) with DIFFERENT
    workspaces. Both must exit cleanly (no lock-acquisition exception under this
    light two-way contention) and the file left behind must be a complete, valid,
    non-corrupted record of exactly ONE of the two writes — never a torn hybrid."""
    ws_x = tmp_path / "ws-x"
    ws_x.mkdir()
    ws_y = tmp_path / "ws-y"
    ws_y.mkdir()
    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(
            target=_write_context_worker, args=(str(handoff_home), TASK, PROJECT, str(ws_x))
        ),
        ctx.Process(
            target=_write_context_worker, args=(str(handoff_home), TASK, PROJECT, str(ws_y))
        ),
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    result = handoff_precheck._load_one_task_context(PROJECT, TASK)
    assert result is not None
    assert result in {(PROJECT, ws_x), (PROJECT, ws_y)}
    # the raw file itself must be a single well-formed JSON object (never two writes
    # interleaved into a corrupted blob).
    raw = handoff_precheck._task_context_path(PROJECT, TASK).read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert parsed["project"] == PROJECT
    assert parsed["workspace"] in {str(ws_x), str(ws_y)}


# ─── Reviewer follow-up: TTL / staleness ─────────────────────────────────────


def test_load_task_context_within_ttl_is_used(handoff_home, workspace):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_load_task_context_expired_past_ttl_returns_none(handoff_home, workspace, capsys):
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    stale_ts = (
        datetime.now(UTC) - timedelta(seconds=handoff_precheck.TASK_CONTEXT_TTL_SECONDS + 60)
    ).isoformat(timespec="seconds")
    path.write_text(
        json.dumps(
            {
                "task": TASK,
                "project": PROJECT,
                "workspace": str(workspace),
                "written_at": stale_ts,
            }
        )
    )
    assert handoff_precheck.load_task_context(TASK) is None
    assert "task-context-expired" in capsys.readouterr().err


def test_load_task_context_just_under_ttl_is_used(handoff_home, workspace):
    # v4/v5: this test relies on the `handoff_home` fixture's explicit
    # `monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", ...)` (NOT on the var merely
    # happening to be absent from the ambient environment `pytest` runs in — that
    # is NOT reliably true; this suite is often run from inside a real Claude Code
    # session, which DOES set it — see the fixture's v5 comment, Finding 3.3d of
    # the R5 external audit), so it deterministically exercises the "unknown"
    # (session-inconclusive) bucket exclusively — the same bucket every other test
    # in this module without an explicit session-id monkeypatch exercises. That
    # bucket's TTL is the SHORT TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS (see
    # load_task_context's v4 docstring), not TASK_CONTEXT_TTL_SECONDS (the
    # session-CONFIRMED "own" bucket's TTL — covered separately below by the
    # session-scoped tests).
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh_ts = (
        datetime.now(UTC)
        - timedelta(seconds=handoff_precheck.TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS - 30)
    ).isoformat(timespec="seconds")
    path.write_text(
        json.dumps(
            {
                "task": TASK,
                "project": PROJECT,
                "workspace": str(workspace),
                "written_at": fresh_ts,
            }
        )
    )
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_load_task_context_missing_written_at_returns_none(handoff_home, workspace):
    # a cache written by a hypothetical future/older schema without the timestamp
    # field must never be trusted indefinitely — no TTL field = can't prove freshness.
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"task": TASK, "project": PROJECT, "workspace": str(workspace)}))
    assert handoff_precheck.load_task_context(TASK) is None


# ─── v4 (R4 external review — gemini "Cross-Project Context Bleed" / time-
# staggered collision): session-scoped ownership fix ─────────────────────────


def test_write_task_context_records_session_id(handoff_home, workspace, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-alpha")
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    raw = json.loads(handoff_precheck._task_context_path(PROJECT, TASK).read_text())
    assert raw["session_id"] == "session-alpha"
    assert raw["session_id_kind"] == "claude-uuid"


def test_load_task_context_own_session_confirmed_and_trusted_full_ttl(
    handoff_home, workspace, monkeypatch, capsys
):
    """A session-CONFIRMED match (same real CLAUDE_CODE_SESSION_ID wrote it) is
    trusted under the full workday-long TTL, and from a cwd that is NOT the
    workspace — proving the fix doesn't regress the core "resolve from anywhere"
    convenience candidate 1 exists for, it just now additionally requires (when a
    real session id is available) that the resolving call be the SAME session."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-alpha")
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)
    assert "task-context-resolved" in capsys.readouterr().err


def test_load_task_context_own_session_ignores_foreign_cache_for_same_slug(
    handoff_home, tmp_path, monkeypatch
):
    """Session-confirmed ownership resolves even when a DIFFERENT project has a
    live cache for the identical task slug written by a foreign session — a
    confirmed match is not "ambiguous" just because strangers share the slug."""
    ws_own = tmp_path / "ws-own"
    ws_own.mkdir()
    ws_foreign = tmp_path / "ws-foreign"
    ws_foreign.mkdir()
    shared_task = "shared-slug"

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-foreign")
    handoff_precheck.write_task_context(shared_task, "foreign-project", ws_foreign)

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-own")
    handoff_precheck.write_task_context(shared_task, PROJECT, ws_own)

    assert handoff_precheck.load_task_context(shared_task) == (PROJECT, ws_own)


def test_load_task_context_foreign_session_match_excluded_not_misrouted(
    handoff_home, tmp_path, monkeypatch
):
    """THE R4 regression case (gemini, "Cross-Project Context Bleed"): project A's
    chain (a real, distinct Claude Code session) has ALREADY written its context
    cache for a task slug. Project B's chain — a genuinely DIFFERENT Claude Code
    session — later calls an omitted-args lookup for the SAME slug BEFORE B has
    written its own cache. Pre-v4 this returned A's (project, workspace) pair
    unambiguously (exactly one cache existed) — a silent cross-project route.
    Post-v4 it must return None: A's cache is POSITIVELY FOREIGN (both sides have
    a real, differing session id), so it's excluded outright regardless of age or
    match count."""
    ws_a = tmp_path / "ws-time-a"
    ws_a.mkdir()
    shared_task = "time-staggered-slug"

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-project-a")
    handoff_precheck.write_task_context(shared_task, "project-time-a", ws_a)

    # Project B's chain: a DIFFERENT real session, and (the crux of the bug) it has
    # NOT written its own cache yet — so the scan sees exactly ONE cache (A's).
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-project-b")
    assert handoff_precheck.load_task_context(shared_task) is None


def test_audit_run_time_staggered_foreign_session_falls_back_to_cwd_default(
    handoff_home, tmp_path, monkeypatch
):
    """End-to-end proof through the real CLI entry point (not just the library
    function) for the exact R4 attack scenario: project A already ran `precheck`
    (real session A); project B's `audit-run --task <same-slug>` (real, DIFFERENT
    session B, omitted --project/--workspace, B has no cache of its own yet) must
    land on B's own safe cwd-default — never silently write into A's workspace."""
    ws_a = tmp_path / "ws-cli-a"
    ws_a.mkdir()
    shared_task = "cli-time-staggered"

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-cli-a")
    handoff_precheck.write_task_context(shared_task, "project-cli-a", ws_a)

    caller_cwd = tmp_path / "caller-cwd-b"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-cli-b")
    ffile = _findings_file(tmp_path, "0" * 40, fid="Ftimestagger")
    rc = codex_audit.main_audit_run(
        ["--task", shared_task, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    # landed on B's own cwd-default project — NEVER project-cli-a.
    assert codex_audit.findings_path(caller_cwd.name, shared_task, 1).exists()
    assert not codex_audit.findings_path("project-cli-a", shared_task, 1).exists()


def test_load_task_context_own_session_collision_across_two_projects_refuses(
    handoff_home, tmp_path, monkeypatch
):
    """Rare edge case: the SAME real session wrote caches for the identical task
    slug in TWO different projects (e.g. a single long session touched both). Even
    though both are confirmed "ours", which one is meant is still genuinely
    ambiguous — refuse rather than guess."""
    ws_x = tmp_path / "ws-own-x"
    ws_x.mkdir()
    ws_y = tmp_path / "ws-own-y"
    ws_y.mkdir()
    shared_task = "own-session-collision"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-both")
    handoff_precheck.write_task_context(shared_task, "own-project-x", ws_x)
    handoff_precheck.write_task_context(shared_task, "own-project-y", ws_y)
    assert handoff_precheck.load_task_context(shared_task) is None


def test_load_task_context_unknown_session_past_unconfirmed_ttl_expires_quickly(
    handoff_home, workspace, capsys
):
    """The residual (session-inconclusive) path's window is now bounded by the
    much shorter TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS, not the (session-confirmed
    "own" bucket's) TASK_CONTEXT_TTL_SECONDS — a cache that would have been well
    within the "own" bucket's TTL is now correctly treated as expired once it's
    past the short unconfirmed window."""
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    past_unconfirmed_ttl_ts = (
        datetime.now(UTC)
        - timedelta(seconds=handoff_precheck.TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS + 30)
    ).isoformat(timespec="seconds")
    path.write_text(
        json.dumps(
            {
                "task": TASK,
                "project": PROJECT,
                "workspace": str(workspace),
                "written_at": past_unconfirmed_ttl_ts,
            }
        )
    )
    assert handoff_precheck.load_task_context(TASK) is None
    assert "task-context-expired" in capsys.readouterr().err


# ─── v5 (R5 external audit — cross-vendor + workflows deep-audit, RED on v4):
# Finding 1 "same-session cross-project time-stagger" fix + Finding 2/3 hardening
# and coverage-gap tests ───────────────────────────────────────────────────────


def test_load_task_context_own_session_stale_past_new_ttl_falls_back_not_misrouted(
    handoff_home, tmp_path, monkeypatch, capsys
):
    """THE R5 regression case (Finding 1, cross-vendor + workflows audit,
    audited-real repro: ``landed_on_a=True, landed_on_b=False``): a REAL, matching
    CLAUDE_CODE_SESSION_ID no longer buys an unbounded (formerly 24h / "spans a
    workday") trust window — see TASK_CONTEXT_TTL_SECONDS's v5 comment for why
    "same session" never implied "same project intent forever" (a coordinator
    session legitimately juggling several projects, this engine's own primary
    operator pattern, can pivot to a brand-new one it has NEVER touched before at
    any moment, with zero observable trace beforehand — there is no signal at
    call time that can prove otherwise, only elapsed time can bound the risk).
    This cache age (just past the NEW, tightened TASK_CONTEXT_TTL_SECONDS) would
    have been silently trusted and misrouted under v4's 24h TTL; v5 correctly
    expires it, so `project-cli-b` (a brand-new project that has never run
    `precheck`) is never silently routed into `project-cli-a`'s cache."""
    ws_a = tmp_path / "ws-time-own-a"
    ws_a.mkdir()
    shared_task = "own-time-staggered-slug"
    session = "session-coordinator"

    path = handoff_precheck._task_context_path("project-time-own-a", shared_task)
    path.parent.mkdir(parents=True, exist_ok=True)
    stale_ts = (
        datetime.now(UTC) - timedelta(seconds=handoff_precheck.TASK_CONTEXT_TTL_SECONDS + 60)
    ).isoformat(timespec="seconds")
    path.write_text(
        json.dumps(
            {
                "task": shared_task,
                "project": "project-time-own-a",
                "workspace": str(ws_a),
                "written_at": stale_ts,
                "session_id": session,
                "session_id_kind": "claude-uuid",
            }
        )
    )

    # SAME real session id, cwd now switched to project-cli-b (never ran
    # precheck), omitted --project/--workspace, same task slug.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert handoff_precheck.load_task_context(shared_task) is None
    assert "task-context-expired" in capsys.readouterr().err


def test_audit_run_own_session_time_staggered_stale_falls_back_to_cwd_default(
    handoff_home, tmp_path, monkeypatch
):
    """End-to-end (real CLI entry point) proof of the Finding 1 fix, modeled on
    ``test_audit_run_time_staggered_foreign_session_falls_back_to_cwd_default``'s
    style: the SAME real session's cache for `project-cli-a`, once past the new
    tightened TTL, must NOT silently route a later `audit-run` for a brand-new
    `project-cli-b` (never ran precheck, omitted --project/--workspace, SAME task
    slug) into A's workspace — it must land on B's own safe cwd-default."""
    session = "session-coordinator-cli"
    ws_a = tmp_path / "ws-cli-own-a"
    ws_a.mkdir()
    shared_task = "own-cli-time-staggered"

    path = handoff_precheck._task_context_path("project-cli-own-a", shared_task)
    path.parent.mkdir(parents=True, exist_ok=True)
    stale_ts = (
        datetime.now(UTC) - timedelta(seconds=handoff_precheck.TASK_CONTEXT_TTL_SECONDS + 60)
    ).isoformat(timespec="seconds")
    path.write_text(
        json.dumps(
            {
                "task": shared_task,
                "project": "project-cli-own-a",
                "workspace": str(ws_a),
                "written_at": stale_ts,
                "session_id": session,
                "session_id_kind": "claude-uuid",
            }
        )
    )

    caller_cwd = tmp_path / "caller-cwd-own-b"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    ffile = _findings_file(tmp_path, "0" * 40, fid="Fowntimestagger")
    rc = codex_audit.main_audit_run(
        ["--task", shared_task, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    # landed on B's own cwd-default project — NEVER project-cli-own-a.
    assert codex_audit.findings_path(caller_cwd.name, shared_task, 1).exists()
    assert not codex_audit.findings_path("project-cli-own-a", shared_task, 1).exists()


def test_load_task_context_writer_real_reader_degraded_resolves_via_unknown_bucket(
    handoff_home, workspace, monkeypatch
):
    """Finding 2 (R5 external audit): the WRITER had a real CLAUDE_CODE_SESSION_ID,
    but the READER cannot observe its own (e.g. a subprocess/wrapper that didn't
    inherit the env var, or a caller that explicitly cleared it) — ``both_real``
    degrades to False even though the writer genuinely was a real session, so the
    record falls into the "unknown" (session-inconclusive) bucket instead of
    "own". This is the CORRECT, conservative outcome — a reader that cannot prove
    sameness must not claim the "own" bucket's TTL — bounded by the short
    TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS like any other session-inconclusive
    match. Prior rounds had ZERO coverage of this specific asymmetric branch
    (independently verified via a probe script per the R5 audit); this locks the
    existing, already-safe behavior in as a regression test. No further code
    hardening is warranted beyond this: the reader has no way to prove identity it
    cannot observe, and the existing degrade-to-"unknown" path already applies the
    conservative short TTL, which is the correct response to that information
    asymmetry."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-writer-real")
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    raw = json.loads(handoff_precheck._task_context_path(PROJECT, TASK).read_text())
    assert raw["session_id_kind"] == "claude-uuid"  # writer really was real

    # Reader degrades: no real session id observable at read time.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_load_task_context_logs_slug_heuristic_via_tag_on_unknown_bucket_hit(
    handoff_home, workspace, capsys
):
    """Test-coverage gap (Finding 3.3a): :func:`_log_context_resolved`'s
    ``via="slug-heuristic"`` tag (the unknown/session-inconclusive resolution
    path) had never been asserted by any test — only ``via="session"`` (the
    own-bucket path, see
    ``test_load_task_context_own_session_confirmed_and_trusted_full_ttl``) was
    covered. Both observability tags must actually appear on the stderr line the
    v4 fix made unconditional."""
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)
    err = capsys.readouterr().err
    assert "task-context-resolved" in err
    assert "via=slug-heuristic" in err


def test_load_task_context_own_bucket_wins_over_coexisting_unknown_bucket_match(
    handoff_home, tmp_path, monkeypatch
):
    """Test-coverage gap (Finding 3.3b): the same task slug can simultaneously
    have an own-bucket match (session-confirmed) in one project AND an
    unknown-bucket match (session-inconclusive) in a different project. The
    own-bucket match must win outright — a confirmed-own match is not
    "ambiguous" just because an unrelated, unconfirmed candidate also exists for
    the same slug (this was already the documented/coded behavior; there was no
    test proving it)."""
    ws_own = tmp_path / "ws-mixed-own"
    ws_own.mkdir()
    ws_unknown = tmp_path / "ws-mixed-unknown"
    ws_unknown.mkdir()
    shared_task = "mixed-bucket-slug"

    # unknown-bucket candidate: written with NO real session id.
    handoff_precheck.write_task_context(shared_task, "mixed-project-unknown", ws_unknown)

    # own-bucket candidate: written AND read by the same real session.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-mixed")
    handoff_precheck.write_task_context(shared_task, "mixed-project-own", ws_own)

    assert handoff_precheck.load_task_context(shared_task) == ("mixed-project-own", ws_own)


def test_warn_context_expired_distinguishes_negative_age_from_genuine_staleness(
    handoff_home, workspace, capsys
):
    """Finding 3.2: a NEGATIVE age_seconds (written_at in the future — clock skew
    or a corrupt timestamp) must be excluded exactly like a genuinely stale
    record, but the wording must not claim the record is merely "old" (the prior
    message printed a confusing ``-2.00h old`` for this case)."""
    path = handoff_precheck._task_context_path(PROJECT, TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    future_ts = (datetime.now(UTC) + timedelta(hours=2)).isoformat(timespec="seconds")
    path.write_text(
        json.dumps(
            {
                "task": TASK,
                "project": PROJECT,
                "workspace": str(workspace),
                "written_at": future_ts,
            }
        )
    )
    assert handoff_precheck.load_task_context(TASK) is None
    err = capsys.readouterr().err
    assert "task-context-anomalous-timestamp" in err
    assert "task-context-expired" not in err


# ─── R6 (post THIRD external-audit round — two independent workflows deep-
# review passes converging on this residual, purely-observational gap): the
# own-bucket ``_log_context_resolved`` line is escalated to a loud WARN ONLY
# when cwd's basename equals the name of an ALREADY-KNOWN other project (a
# stronger, rarer signal than the naive "cwd != cached project" comparison v5
# explicitly rejected for flooding the log on ordinary, correct chained calls)
# ────────────────────────────────────────────────────────────────────────────


def test_load_task_context_own_session_cwd_matches_known_other_project_warns(
    handoff_home, tmp_path, monkeypatch, capsys
):
    """cwd's basename exactly equals the name of a DIFFERENT project that
    already has its own directory under $HANDOFF_HOME (i.e. a real, previously
    -known project — not just any orchestrator directory name). The
    session-confirmed ``own`` bucket still resolves and returns the CACHED
    (project, workspace) pair unchanged (routing is never altered — this is
    observability-only), but the log line escalates from the routine INFO
    ``task-context-resolved`` to the new, loud
    ``task-context-cross-project-own-hit`` WARN."""
    ws = tmp_path / "ws-r6-own"
    ws.mkdir()
    other_project = "other-known-project"
    # "other-known-project" is a real, already-known project — it has its own
    # directory under $HANDOFF_HOME (as if it had itself run `precheck` before).
    (handoff_home / other_project).mkdir()

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-r6")
    handoff_precheck.write_task_context(TASK, PROJECT, ws)

    # Caller's cwd is a DIFFERENT directory that just happens to be NAMED
    # exactly like the already-known "other-known-project".
    caller_cwd = tmp_path / other_project
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)

    result = handoff_precheck.load_task_context(TASK)
    # Routing is UNCHANGED — still the session-confirmed cache hit, not None
    # and not silently redirected to "other-known-project".
    assert result == (PROJECT, ws)

    err = capsys.readouterr().err
    assert "task-context-cross-project-own-hit" in err
    assert other_project in err
    assert PROJECT in err
    # The routine INFO tag must NOT also appear — the WARN replaces it for
    # this specific hit, it doesn't merely add noise alongside it.
    assert "task-context-resolved" not in err


def test_load_task_context_own_session_unrelated_cwd_still_only_logs_info(
    handoff_home, tmp_path, monkeypatch, capsys
):
    """Guard against the naive, audit-rejected implementation: an ordinary
    chained call from an orchestrator/coordinator cwd whose basename does NOT
    correspond to any already-known project (the COMMON, legitimate shape of
    real ``audit-run``/etc. invocations — see the R5 comment on
    ``load_task_context``) must keep printing only the routine INFO
    ``task-context-resolved`` line, via=session — the new WARN must NOT fire
    just because cwd's basename differs from the cached project name."""
    ws = tmp_path / "ws-r6-unrelated"
    ws.mkdir()

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-r6-unrelated")
    handoff_precheck.write_task_context(TASK, PROJECT, ws)

    # Orchestrator cwd — its basename ("caller-cwd-unrelated") is NOT the name
    # of any directory under $HANDOFF_HOME (only "demo"/PROJECT exists there).
    caller_cwd = tmp_path / "caller-cwd-unrelated"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)

    assert handoff_precheck.load_task_context(TASK) == (PROJECT, ws)
    err = capsys.readouterr().err
    assert "task-context-resolved" in err
    assert "via=session" in err
    assert "task-context-cross-project-own-hit" not in err


def test_cwd_matches_known_other_project_oserror_degrades_to_info_log(
    handoff_home, tmp_path, monkeypatch, capsys
):
    """R7 (post cross-vendor audit — codex, final pre-merge round-up review):
    ``Path.cwd()`` (``os.getcwd()``) raises ``FileNotFoundError`` (an
    ``OSError`` subclass) if the process's cwd has been deleted or is
    otherwise unreachable. ``_cwd_matches_known_other_project`` is a purely
    observational cross-check on an already-successful ``own``-bucket hit —
    a cwd lookup failure there must degrade to "no signal" (``None``), never
    propagate and crash a call that would otherwise cleanly resolve from the
    session cache."""
    ws = tmp_path / "ws-r7-cwd-oserror"
    ws.mkdir()
    # A real, already-known "other" project directory exists — if the OSError
    # guard were missing/broken and cwd() somehow still resolved to this name,
    # the WARN would fire instead. Its presence here proves the assertions
    # below exercise the OSError path, not just "cwd didn't match anything".
    other_project = "other-known-project-r7"
    (handoff_home / other_project).mkdir()

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-r7")
    handoff_precheck.write_task_context(TASK, PROJECT, ws)

    def _boom():
        raise OSError("[Errno 2] No such file or directory (deleted cwd)")

    monkeypatch.setattr(handoff_precheck.Path, "cwd", _boom)

    # Routing is UNCHANGED — still resolves the session-confirmed cache hit,
    # never raises and never falls back to None.
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, ws)

    err = capsys.readouterr().err
    # Degrades to the routine INFO line (the same one an unrelated/non-
    # matching cwd would print) — NOT the escalated WARN, which itself calls
    # ``Path.cwd()`` again to render its message and so must never be reached
    # down this path.
    assert "task-context-resolved" in err
    assert "via=session" in err
    assert "task-context-cross-project-own-hit" not in err


def test_cross_project_same_task_slug_does_not_clobber(handoff_home, tmp_path, capsys):
    """Reviewer-flagged core fix: two DIFFERENT projects using the IDENTICAL task
    slug must NOT silently overwrite each other's cache, and a later omitted-args
    lookup must NEVER silently pick one over the other (that could route project A's
    audit findings into project B's workspace)."""
    ws_a = tmp_path / "ws-a"
    ws_a.mkdir()
    ws_b = tmp_path / "ws-b"
    ws_b.mkdir()
    shared_task = "q2-sec-audit"

    handoff_precheck.write_task_context(shared_task, "project-a", ws_a)
    handoff_precheck.write_task_context(shared_task, "project-b", ws_b)

    # Both per-project files independently survive — neither clobbered the other.
    assert handoff_precheck._load_one_task_context("project-a", shared_task) == (
        "project-a",
        ws_a,
    )
    assert handoff_precheck._load_one_task_context("project-b", shared_task) == (
        "project-b",
        ws_b,
    )

    # The project-agnostic lookup (what audit-run/-disposition/-close actually call)
    # detects the ambiguity and refuses to guess — returns None, NOT either project.
    assert handoff_precheck.load_task_context(shared_task) is None
    err = capsys.readouterr().err
    assert "task-context-collision" in err
    assert "project-a" in err
    assert "project-b" in err


def test_cross_project_collision_falls_back_to_cwd_default_not_wrong_project(
    handoff_home, tmp_path, monkeypatch
):
    """End-to-end proof for the reviewer's concrete attack scenario: with a genuine
    slug collision in place, an audit-run call that omits --project/--workspace must
    land on the SAFE cwd-default (never either colliding project) — never a silent
    cross-project write."""
    ws_a = tmp_path / "ws-a2"
    ws_a.mkdir()
    ws_b = tmp_path / "ws-b2"
    ws_b.mkdir()
    shared_task = "q2-sec-audit-2"
    handoff_precheck.write_task_context(shared_task, "project-a2", ws_a)
    handoff_precheck.write_task_context(shared_task, "project-b2", ws_b)

    caller_cwd = tmp_path / "caller-cwd"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)
    ffile = _findings_file(tmp_path, "0" * 40, fid="Fcollide")
    rc = codex_audit.main_audit_run(
        ["--task", shared_task, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    # landed on the cwd default (caller_cwd's own basename) — NOT project-a2/-b2.
    assert codex_audit.findings_path(caller_cwd.name, shared_task, 1).exists()
    assert not codex_audit.findings_path("project-a2", shared_task, 1).exists()
    assert not codex_audit.findings_path("project-b2", shared_task, 1).exists()


def test_prune_removes_terminal_task_context_cache(handoff_home, workspace):
    """Cleanup mechanism (external-review ask #2): once a task is terminal (has a
    queue/<task>.done marker), `handoff prune --execute` removes its dead
    context/<task>.json cache — the same terminal-task detection prune already uses
    for heartbeat/529/uri/worker_reported sidecars, no new staleness heuristic."""
    from handoff_fanout import prune

    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    context_file = handoff_home / PROJECT / "context" / f"{TASK}.json"
    assert context_file.exists()

    queue_dir = handoff_home / PROJECT / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / f"{TASK}.done").write_text("{}")

    records = prune.find_prunable(handoff_home)
    assert any(context_file in rec["files"] for rec in records)

    rc = prune.main(["--execute"])
    assert rc == 0
    assert not context_file.exists()


def test_prune_leaves_active_task_context_cache_alone(handoff_home, workspace):
    """A NON-terminal task's context cache must survive prune (no .done marker yet —
    the chain may still be mid-flight and need the cache)."""
    from handoff_fanout import prune

    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    context_file = handoff_home / PROJECT / "context" / f"{TASK}.json"
    queue_dir = handoff_home / PROJECT / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / f"{TASK}.md").write_text("# active task, no .done yet\n")

    rc = prune.main(["--execute"])
    assert rc == 0
    assert context_file.exists()


# ─── Candidate 1: precheck writes + reads its own cache ─────────────────────


def test_precheck_writes_context_on_explicit_args(handoff_home, workspace):
    rc = handoff_precheck.main(
        ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace)]
    )
    assert rc == 0
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_precheck_reads_own_context_when_args_omitted(
    handoff_home, workspace, tmp_path, monkeypatch
):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    # cwd is deliberately NOT workspace — if the cache were ignored this would
    # default to the WRONG project (basename of `elsewhere`), proving the cache
    # (not a coincidental cwd match) is what resolved this call.
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    out = handoff_home / PROJECT / "precheck" / f"{TASK}.retro.evidence.json"
    rc = handoff_precheck.main(["--task", TASK, "--output", str(out)])
    assert rc == 0
    body = json.loads(out.read_text())
    assert body["project"] == PROJECT


def test_precheck_no_context_and_no_args_falls_back_to_cwd_default(handoff_home, workspace):
    # No cache written; `workspace` fixture already chdir'd into `ws`. Must be
    # BYTE-IDENTICAL to pre-candidate-1 behavior: project defaults to
    # basename(cwd) — no new error, no new silent guess.
    out = handoff_home / workspace.name / "precheck" / f"{TASK}.retro.evidence.json"
    rc = handoff_precheck.main(["--task", TASK, "--output", str(out)])
    assert rc == 0
    body = json.loads(out.read_text())
    assert body["project"] == workspace.name


def test_precheck_explicit_args_override_context(handoff_home, workspace, tmp_path):
    # a STALE cache already exists for the SAME project (e.g. left over from an
    # earlier, now-wrong workspace) — explicit --project/--workspace must win
    # outright (never even consult it) AND refresh it to the new correct pair.
    stale_ws = tmp_path / "stale-ws"
    stale_ws.mkdir()
    handoff_precheck.write_task_context(TASK, PROJECT, stale_ws)
    rc = handoff_precheck.main(
        ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace)]
    )
    assert rc == 0
    assert handoff_precheck._load_one_task_context(PROJECT, TASK) == (PROJECT, workspace)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_precheck_explicit_args_never_derailed_by_other_projects_cache(
    handoff_home, workspace, tmp_path
):
    # A DIFFERENT project's cache for the SAME task slug exists (the cross-project
    # collision scenario) — explicit --project/--workspace must be completely
    # unaffected: precheck with explicit args never calls the ambiguous scanner at
    # all, so a colliding sibling project's cache cannot derail it.
    other_ws = tmp_path / "other-ws"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    rc = handoff_precheck.main(
        ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace)]
    )
    assert rc == 0
    assert handoff_precheck._load_one_task_context(PROJECT, TASK) == (PROJECT, workspace)


# ─── Candidate 1: audit-run / audit-disposition consult the cache ───────────


def test_audit_run_uses_context_when_args_omitted(handoff_home, workspace, tmp_path, monkeypatch):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    other_cwd = tmp_path / "elsewhere2"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    ffile = _findings_file(tmp_path, _head(workspace))
    rc = codex_audit.main_audit_run(
        ["--task", TASK, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    assert codex_audit.findings_path(PROJECT, TASK, 1).exists()


def test_audit_run_no_context_falls_back_to_cwd_default(handoff_home, workspace, tmp_path):
    # Unchanged pre-candidate-1 behavior when neither a cache nor explicit
    # --project/--workspace exist.
    ffile = _findings_file(tmp_path, _head(workspace))
    rc = codex_audit.main_audit_run(
        ["--task", TASK, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    assert codex_audit.findings_path(workspace.name, TASK, 1).exists()


def test_audit_run_explicit_args_override_context(handoff_home, workspace, tmp_path):
    other_ws = tmp_path / "other-ws3"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    ffile = _findings_file(tmp_path, _head(workspace))
    rc = codex_audit.main_audit_run(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--run-index",
            "1",
            "--findings-file",
            str(ffile),
        ]
    )
    assert rc == 0
    assert codex_audit.findings_path(PROJECT, TASK, 1).exists()
    assert not codex_audit.findings_path("wrong-project", TASK, 1).exists()


def test_audit_disposition_uses_context_when_args_omitted(
    handoff_home, workspace, tmp_path, monkeypatch
):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    other_cwd = tmp_path / "elsewhere3"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--finding-id",
            "F1",
            "--finding-hash",
            "sha256:" + "a" * 64,
            "--original-severity",
            "P0",
            "--disposition",
            "fixed",
            "--fix-commit",
            "d" * 40,
        ]
    )
    assert rc == 0
    assert len(codex_audit.load_dispositions(PROJECT, TASK)) == 1


# ─── Candidate 1: direct unit coverage of the shared resolver (also covers the
# audit-close call site without standing up its heavier retro/worktree rig) ──


def test_resolve_project_workspace_context_priority(handoff_home, workspace):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    args = SimpleNamespace(task=TASK, project=None, workspace=None)
    assert codex_audit._resolve_project_workspace(args) == (PROJECT, workspace)


def test_resolve_project_workspace_explicit_wins_over_context(handoff_home, workspace, tmp_path):
    other_ws = tmp_path / "other-ws4"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    args = SimpleNamespace(task=TASK, project=PROJECT, workspace=str(workspace))
    project, ws = codex_audit._resolve_project_workspace(args)
    assert project == PROJECT
    assert ws == workspace.resolve()


def test_resolve_project_workspace_no_context_cwd_default(handoff_home, workspace):
    args = SimpleNamespace(task=TASK, project=None, workspace=None)
    project, ws = codex_audit._resolve_project_workspace(args)
    assert project == workspace.name
    assert ws == workspace.resolve()


def test_resolve_project_workspace_partial_explicit_skips_context(
    handoff_home, workspace, tmp_path
):
    """Giving ONLY --project (still omitting --workspace) must ALSO skip the cache —
    matches the pre-existing "any explicit flag defaults the other via cwd" behavior,
    not a half-cached hybrid."""
    other_ws = tmp_path / "other-ws5"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    args = SimpleNamespace(task=TASK, project=PROJECT, workspace=None)
    project, ws = codex_audit._resolve_project_workspace(args)
    assert project == PROJECT
    assert ws == workspace.resolve()  # cwd default, NOT other_ws from the cache


# ─── Candidate 2: audit-disposition --dispositions-file batch mode ──────────


def test_audit_disposition_batch_success(handoff_home, workspace):
    batch = [
        _fixed_disposition("F1", "a"),
        {
            "finding_id": "F2",
            "finding_hash": "sha256:" + "b" * 64,
            "original_severity": "P2",
            "disposition": "deferred",
            "scope_ruling": "docs/scope.md",
        },
    ]
    bfile = workspace / "dispositions.json"
    bfile.write_text(json.dumps(batch))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 0
    recorded = codex_audit.load_dispositions(PROJECT, TASK)
    assert len(recorded) == 2
    assert {d["finding_id"] for d in recorded} == {"F1", "F2"}


def test_audit_disposition_batch_preserves_prior_dispositions(handoff_home, workspace):
    # append_disposition (single mode) already wrote F0; the batch call must ADD to
    # it, not clobber it (load-append-write, same invariant as single mode).
    codex_audit.append_disposition(PROJECT, TASK, _fixed_disposition("F0", "0"))
    bfile = workspace / "dispositions.json"
    bfile.write_text(json.dumps([_fixed_disposition("F1", "a")]))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 0
    ids = {d["finding_id"] for d in codex_audit.load_dispositions(PROJECT, TASK)}
    assert ids == {"F0", "F1"}


def test_audit_disposition_batch_missing_file(handoff_home, workspace):
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(workspace / "does-not-exist.json"),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_bad_json(handoff_home, workspace):
    bfile = workspace / "bad.json"
    bfile.write_text("{not valid json")
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_not_a_list_rejected(handoff_home, workspace):
    bfile = workspace / "not-a-list.json"
    bfile.write_text(json.dumps({"finding_id": "F1"}))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_empty_array_rejected(handoff_home, workspace):
    bfile = workspace / "empty.json"
    bfile.write_text("[]")
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_and_single_flag_conflict(handoff_home, workspace):
    bfile = workspace / "one.json"
    bfile.write_text(json.dumps([_fixed_disposition("F1", "a")]))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
            "--finding-id",
            "F1",  # single-mode flag ALSO given — must be a hard error, not file-wins
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_invalid_entry_aborts_whole_batch(handoff_home, workspace):
    batch = [
        _fixed_disposition("F1", "a"),
        {
            "finding_id": "F2",
            "finding_hash": "sha256:" + "b" * 64,
            "original_severity": "P0",
            "disposition": "fixed",
            # MISSING fix_commit — shape-invalid per validate_disposition_shape
        },
    ]
    bfile = workspace / "bad-entry.json"
    bfile.write_text(json.dumps(batch))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    # NOTHING partially written — not even the valid F1 entry that preceded F2.
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_unknown_field_rejected(handoff_home, workspace):
    # owner_override_ref is read by validate_disposition_shape but NOT exposed by any
    # single-mode CLI flag — batch mode must not grant it as a side door.
    batch = [
        {
            "finding_id": "F1",
            "finding_hash": "sha256:" + "a" * 64,
            "original_severity": "P0",
            "disposition": "owner_override",
            "owner_ack_token": "tok",
            "owner_override_ref": "docs/x.md",
        }
    ]
    bfile = workspace / "unknown-field.json"
    bfile.write_text(json.dumps(batch))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_entry_not_an_object_rejected(handoff_home, workspace):
    bfile = workspace / "entry-not-object.json"
    bfile.write_text(json.dumps([_fixed_disposition("F1", "a"), "not-an-object"]))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


# ─── Candidate 2: single-flag mode stays byte-identical ─────────────────────


def test_audit_disposition_single_mode_unchanged(handoff_home, workspace):
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--finding-id",
            "F1",
            "--finding-hash",
            "sha256:" + "a" * 64,
            "--original-severity",
            "P0",
            "--disposition",
            "fixed",
            "--fix-commit",
            "d" * 40,
        ]
    )
    assert rc == 0
    assert len(codex_audit.load_dispositions(PROJECT, TASK)) == 1


def test_audit_disposition_single_mode_missing_required_clean_error(handoff_home, workspace):
    # Pre-candidate-2, argparse's own required=True raised SystemExit(2) for this;
    # candidate 2 moves the check to code (required flags now default=None so batch
    # mode can leave them unset) — a NEW error shape, but ONLY for an invocation that
    # was already failing before (never a regression for any call that used to
    # succeed, since a successful single-mode call always supplied all 4).
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--finding-id",
            "F1",
            # missing --finding-hash / --original-severity / --disposition
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_single_mode_bad_shape_still_rejected(handoff_home, workspace):
    # Regression guard for the exact pre-existing test_cli_audit_disposition_rejects_bad_shape
    # case (disposition=fixed with no --fix-commit) — single mode must still route through
    # append_disposition (not append_dispositions_batch's "item 0:"-prefixed message) so the
    # error text is byte-identical to before candidate 2.
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--finding-id",
            "F1",
            "--finding-hash",
            "sha256:" + "a" * 64,
            "--original-severity",
            "P0",
            "--disposition",
            "fixed",
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


# ─── Candidate 2: append_dispositions_batch — library level atomicity ───────


def test_append_dispositions_batch_atomic_all_or_nothing(handoff_home):
    good = _fixed_disposition("F1", "a")
    bad = {"finding_id": "F2"}  # missing required fields
    with pytest.raises(ValueError, match=r"^item 1: "):
        codex_audit.append_dispositions_batch(PROJECT, TASK, [good, bad])
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_append_dispositions_batch_writes_all_in_one_shot(handoff_home):
    entries = [
        _fixed_disposition("F1", "a"),
        {
            "finding_id": "F2",
            "finding_hash": "sha256:" + "b" * 64,
            "original_severity": "P2",
            "disposition": "deferred",
            "scope_ruling": "docs/s.md",
        },
    ]
    result = codex_audit.append_dispositions_batch(PROJECT, TASK, entries)
    assert result == entries
    assert codex_audit.load_dispositions(PROJECT, TASK) == entries


def test_check_dispositions_file_entry_rejects_non_dict():
    assert codex_audit._check_dispositions_file_entry("nope") == "must be a JSON object"


def test_check_dispositions_file_entry_rejects_unknown_field():
    err = codex_audit._check_dispositions_file_entry({"finding_id": "F1", "bogus": 1})
    assert err is not None
    assert "bogus" in err


def test_check_dispositions_file_entry_accepts_known_fields():
    assert codex_audit._check_dispositions_file_entry(_fixed_disposition()) is None
