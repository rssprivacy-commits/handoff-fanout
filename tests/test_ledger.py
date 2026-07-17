"""HF-v2 Phase 1a event ledger — additive shadow observer tests.

Covers the DoD test list (brief §1.7 / design §6):
  * covered-kind parity (python-covered kinds -> OK on a synthetic round-trip)
  * real mixed-ownership assertion (launcher/out-of-band kinds -> UNVERIFIABLE, never
    OK/discrepancy)
  * fault injection: ``ledger/`` read-only -> primary flow unaffected + spool grows +
    verify reports DEGRADED, never a false OK
  * readiness probe failure -> fail-closed (double-write disabled), never blocks the
    primary write
  * "append failure path never does the FIRST mkdir of ledger-state/" negative assertion
  * spool overflow -> sticky marker -> verify never reports OK for a covered kind
  * verify output always carries an epoch id
  * torn tail line tolerance
  * concurrent interleaved appends
  * atomic.py / dump.py / spawn.py facades stay no-ops when ``ledger=None`` (existing
    full suite regression is run separately; see known-test-failures.md conventions)
"""

from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path

import pytest

from handoff_fanout import atomic, ledger


def _ref(home: Path, project: str, task: str, kind: str, writer: str = "test") -> ledger.LedgerWrite:
    return ledger.LedgerWrite(home=home, project=project, task=task, kind=kind, writer=writer)


@pytest.fixture(autouse=True)
def _clear_ready_cache():
    """``is_spool_ready_cached`` memoizes per (home, project) — tests use fresh tmp_path
    homes each time, but clear defensively so a probe-failure test never leaks a False
    into a later test that reuses the same literal path (unlikely but cheap to guard)."""
    ledger._READY_CACHE.clear()
    yield
    ledger._READY_CACHE.clear()


# ─── append / replay parity ──────────────────────────────────────────────────────


def test_append_replay_last_write_wins(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    ref = _ref(home, "demo", "t1", "queue.uri")
    ledger.record(ref, home / "demo" / "queue" / "t1.uri", op=ledger.OP_UPDATE, content_hash="aaa")
    ledger.record(ref, home / "demo" / "queue" / "t1.uri", op=ledger.OP_UPDATE, content_hash="bbb")
    state, torn, corrupt = ledger.replay(home, "demo")
    assert torn is False
    assert corrupt == 0
    entry = state["demo/queue/t1.uri"]
    assert entry["content_hash"] == "bbb"
    assert entry["exists"] is True


def test_delete_tombstone_hash_when_readable(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    path = home / "demo" / "queue" / "t1.uri"
    path.parent.mkdir(parents=True)
    path.write_text("hello", encoding="utf-8")
    ref = _ref(home, "demo", "t1", "queue.uri")
    ledger.ledger_unlink(path, ledger=ref)
    events = ledger.tail(home, "demo", 10)
    assert events[-1]["op"] == "delete"
    assert events[-1]["content_hash"] == ledger.content_hash16(b"hello")
    assert not path.exists()


def test_delete_noop_when_absent_emits_nothing(tmp_path: Path) -> None:
    """Committed-event principle extended to deletes: an idempotent cleanup unlink
    against an already-absent file is not a real deletion and must not be logged."""
    home = tmp_path / "handoff"
    path = home / "demo" / "queue" / "ghost.uri"
    ref = _ref(home, "demo", "ghost", "queue.uri")
    ledger.ledger_unlink(path, ledger=ref)  # missing_ok=True default, file never existed
    assert ledger.tail(home, "demo", 10) == []


def test_touch_and_write_text_facades(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    # Every real call site guarantees its parent dir exists before calling these facades
    # (P1-4: they deliberately do NOT auto-mkdir) — mirror that here.
    (home / "demo" / "queue").mkdir(parents=True)
    done_path = home / "demo" / "queue" / "t1.done"
    ledger.ledger_touch(done_path, ledger=_ref(home, "demo", "t1", "queue.done"))
    assert done_path.exists()
    blocked_path = home / "demo" / "queue" / "t1.BLOCKED.md"
    ledger.ledger_write_text(
        blocked_path, "# blocked", ledger=_ref(home, "demo", "t1", "queue.BLOCKED.md")
    )
    assert blocked_path.read_text() == "# blocked"
    events = ledger.tail(home, "demo", 10)
    ops = {(e["kind"], e["op"]) for e in events}
    assert ("queue.done", "create") in ops
    assert ("queue.BLOCKED.md", "update") in ops


def test_ledger_none_is_total_noop(tmp_path: Path) -> None:
    """Every facade must be a byte-identical no-op when ``ledger=None`` (feature off)."""
    home = tmp_path / "handoff"
    p1 = tmp_path / "a.uri"
    atomic.atomic_replace(p1, "x", ledger=None)
    p2 = tmp_path / "b.txt"
    ledger.ledger_write_text(p2, "y", ledger=None)
    ledger.ledger_touch(tmp_path / "c.done", ledger=None)
    ledger.ledger_unlink(p1, ledger=None)
    assert not (home / "demo").exists()  # no ledger dir was ever created


# ─── P1-4: ledger=None must do ZERO extra IO / never change parent-dir semantics ──


def test_ledger_unlink_ledger_none_skips_the_pre_unlink_read(tmp_path: Path, monkeypatch) -> None:
    """``ledger=None`` (feature off, or an explicitly-excluded kind like the
    ``.handoff.code-workspace`` editor payload — census §1.2) must be a byte-identical
    no-op vs. the raw ``path.unlink(missing_ok=...)`` it replaced: no pre-unlink content
    read (that read exists ONLY to compute a tombstone hash nobody will consume when
    ``ledger`` is ``None``)."""

    def _boom(path):
        raise AssertionError("pre-unlink snapshot must not run when ledger=None")

    monkeypatch.setattr(ledger, "_pre_unlink_snapshot", _boom)
    path = tmp_path / "t1.uri"
    path.write_text("content", encoding="utf-8")
    ledger.ledger_unlink(path, ledger=None)  # must not raise
    assert not path.exists()


def test_ledger_unlink_ledger_none_preserves_missing_ok_semantics(tmp_path: Path) -> None:
    path = tmp_path / "ghost.uri"
    ledger.ledger_unlink(path, ledger=None)  # missing_ok=True default: silent no-op
    with pytest.raises(FileNotFoundError):
        ledger.ledger_unlink(path, missing_ok=False, ledger=None)


def test_ledger_touch_and_write_text_do_not_auto_mkdir_parent(tmp_path: Path) -> None:
    """Every migrated call site already guarantees its parent dir exists (its own
    explicit ``mkdir`` or an earlier write into the same dir) — the raw ``.touch()`` /
    ``.write_text()`` these facades replaced never auto-created a missing parent, and the
    facade must not silently start doing so (design: "mkdir 语义与原 call-site 逐点核对
    （原来没有就不加）")."""
    missing_parent = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError):
        ledger.ledger_touch(missing_parent / "t1.done", ledger=None)
    with pytest.raises(FileNotFoundError):
        ledger.ledger_write_text(missing_parent / "t1.BLOCKED.md", "x", ledger=None)


# ─── covered-kind parity via the real atomic.py chokepoints ──────────────────────


def test_covered_kind_parity_create_update_delete(tmp_path: Path) -> None:
    # ack.queued (not queue.uri/queue.md — both are UNVERIFIABLE, see the mixed-ownership
    # tests below and P1-A's fix2 reclassification; ack.queued has no launcher-side AND no
    # python-uncovered writer, so it is a genuinely covered kind).
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    path = home / project / "ack" / f"{task}.queued"

    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "ack.queued"))
    atomic.atomic_replace(path, "v2", ledger=_ref(home, project, task, "ack.queued"))
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.queued"]["state"] == ledger.STATE_OK
    assert report["kinds"]["ack.queued"]["extra"] == []
    assert report["kinds"]["ack.queued"]["missing"] == []

    ledger.ledger_unlink(path, ledger=_ref(home, project, task, "ack.queued"))
    report2 = ledger.verify(home, project, task)
    assert report2["kinds"]["ack.queued"]["state"] == ledger.STATE_OK  # both sides agree: gone


def test_atomic_create_only_records_the_winner(tmp_path: Path) -> None:
    """A lost ``atomic_create`` race (returns False) must not fabricate a create event —
    the loser didn't write anything, so recording one would be a false ``extra`` risk."""
    home = tmp_path / "handoff"
    path = home / "demo" / "ack" / "t1.worktree_marker"
    ref = _ref(home, "demo", "t1", "ack.worktree")
    assert atomic.atomic_create(path, ledger=ref) is True
    assert atomic.atomic_create(path, ledger=ref) is False  # loses the race
    events = ledger.tail(home, "demo", 10)
    assert len(events) == 1
    assert events[0]["op"] == "create"


def test_content_mismatch_detected(tmp_path: Path) -> None:
    """If the ledger's last-known hash disagrees with what's really on disk (e.g. a
    non-facade write slipped in), verify must surface content_mismatch, never silently OK."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    path = home / project / "ack" / f"{task}.queued"
    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "ack.queued"))
    path.write_text("tampered-not-via-facade", encoding="utf-8")  # bypasses the ledger
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED
    assert report["kinds"]["ack.queued"]["content_mismatch"] == [f"{project}/ack/{task}.queued"]


# ─── real mixed-ownership assertion (AC-1's honest 1a expectation) ───────────────


def test_mixed_ownership_kind_is_unverifiable_not_ok_or_extra(tmp_path: Path) -> None:
    """queue.heartbeat is written out-of-band (an AI session's bare `touch`, per
    templates.py) — dump.py only ever deletes it. A real file present on disk that the
    ledger never created must be UNVERIFIABLE, NEVER "extra" (that would misreport an
    out-of-band writer's legitimate activity as ledger corruption) and NEVER "OK" (design
    AC-1: uncovered writers can never be silently vetted)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    hb = home / project / "queue" / f"{task}.heartbeat"
    hb.parent.mkdir(parents=True)
    hb.write_text("", encoding="utf-8")  # the AI session's bare `touch`, out-of-band

    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["queue.heartbeat"]
    assert kind_report["state"] == ledger.STATE_UNVERIFIABLE
    assert kind_report["extra"] == []
    assert kind_report["uncovered_writers"]


def test_launcher_owned_kinds_covered_since_1b2_except_spawned(tmp_path: Path) -> None:
    """1b-2 (launcher slice) hooked the launcher's bash write points into
    `handoff ledger append` and promoted ack.spawned/ack.submitted/launched. 1b-2 fix1's
    delete-side instruction-text scan then demoted ack.spawned again: watchdog.py:923
    (`_mark_stale_spawn`, live mode-5) teaches the operator/AI a bare
    `rm <ack/task.spawned>` — an uncovered DELETE writer, so per AC-1 the whole kind is
    UNVERIFIABLE (the create-side hookup stands; the promotion was an over-claim).
    ack.submitted/launched are NOT in that rm line (census §1.1d scan) and stay covered."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    for kind in ("ack.submitted", "launched"):
        assert kind in ledger.COVERED_KINDS
        assert kind not in ledger.UNVERIFIABLE_KINDS
    assert "ack.spawned" not in ledger.COVERED_KINDS
    assert "watchdog.py:923" in ledger.UNVERIFIABLE_KINDS["ack.spawned"][0]
    # a covered launcher kind the ledger knows about verifies clean (OK)
    ack = home / project / "ack" / f"{task}.submitted"
    ack.parent.mkdir(parents=True)
    ack.write_text("2026-07-06\ndetail\n", encoding="utf-8")
    ref = ledger.LedgerWrite(
        home=home, project=project, task=task, kind="ack.submitted",
        writer="auto-continue.sh", source="bash-launcher",
    )
    ledger.record(ref, ack, op=ledger.OP_CREATE, content_hash=ledger.content_hash16(ack.read_bytes()))
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.submitted"]["state"] == ledger.STATE_OK
    # ...a covered kind's file the ledger has NO record of is an honest divergence
    # (extra→DEGRADED), never a silent pass — the pre-1b-2 stock-file signal.
    stray = home / project / "launched" / f"{task}-123.txt"
    stray.parent.mkdir(parents=True)
    stray.write_text("2026-07-06\nstray\n", encoding="utf-8")
    report = ledger.verify(home, project, task)
    assert report["kinds"]["launched"]["state"] == ledger.STATE_DEGRADED
    assert report["kinds"]["launched"]["extra"] == [f"{project}/launched/{task}-123.txt"]
    # ...while the demoted ack.spawned reports UNVERIFIABLE even for an eventless
    # on-disk file — never OK, never a discrepancy count (AC-1: no provenance guessing).
    spawned = home / project / "ack" / f"{task}.spawned"
    spawned.write_text("2026-07-06\neventless\n", encoding="utf-8")
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.spawned"]["state"] == ledger.STATE_UNVERIFIABLE
    assert report["kinds"]["ack.spawned"]["extra"] == []
    assert report["kinds"]["ack.spawned"]["uncovered_writers"]


def test_queue_uri_is_unverifiable_even_on_a_perfectly_clean_round_trip(tmp_path: Path) -> None:
    """P1-3 fix, reason updated by 1b-2: the launcher's mv (both directions) is NOW
    instrumented, but prune.py's terminal-task cleanup bare-unlinks queue/<task>.uri
    (SIDECAR_EXTS includes "uri") and stays outside the 1b-2 slice — one uncovered
    delete writer keeps the WHOLE kind UNVERIFIABLE even when the python-side ledger and
    the on-disk file agree perfectly (AC-1: 禁凑 covered; see census §1.1/§1.1c)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    path = home / project / "queue" / f"{task}.uri"
    ref = _ref(home, project, task, "queue.uri")
    atomic.atomic_replace(path, "WORKSPACE=x\nURI=y\n", ledger=ref)
    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["queue.uri"]
    assert kind_report["state"] == ledger.STATE_UNVERIFIABLE
    assert kind_report["extra"] == []
    assert kind_report["uncovered_writers"]
    assert "queue.uri" in ledger.UNVERIFIABLE_KINDS
    assert "queue.uri" not in ledger.COVERED_KINDS


def test_uncensused_kind_defaults_unverifiable(tmp_path: Path) -> None:
    """A kind neither in COVERED_KINDS nor UNVERIFIABLE_KINDS (a future writer nobody
    census'd yet) must fail SAFE to UNVERIFIABLE, never silently OK."""
    home = tmp_path / "handoff"
    ref = _ref(home, "demo", "t1", "totally.unknown.kind")
    ledger.record(ref, home / "demo" / "queue" / "t1.unknown", op=ledger.OP_CREATE, content_hash="x")
    report = ledger.verify(home, "demo", "t1")
    assert report["kinds"]["totally.unknown.kind"]["state"] == ledger.STATE_UNVERIFIABLE


# ─── 1b: watchdog.py/worktree.py/gc_singlepane.py's previously-uncovered call sites ──
# now thread `ledger=`/`cfg` — the census reclassifies each of these 6 kinds COVERED
# (docs/ledger-writer-census.md, 1b). A clean facade round-trip through the FIX site
# (not just dump.py's happy path) now reports OK, proving the fix, not just the
# classification flip.


def test_queue_md_is_covered_after_watchdog_1b_fix(tmp_path: Path) -> None:
    """1b closed watchdog.py's degraded fan-in path (mode 3, `_dump_degraded_fan_in`) —
    it now threads `ledger=_lref(cfg, project, fan_in_task, "queue.md")` through its
    `atomic.atomic_replace` call, so `queue.md` has no remaining uncovered writer."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    assert "queue.md" in ledger.COVERED_KINDS
    assert "queue.md" not in ledger.UNVERIFIABLE_KINDS
    path = home / project / "queue" / f"{task}.md"
    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "queue.md"))
    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["queue.md"]
    assert kind_report["state"] == ledger.STATE_OK
    assert kind_report["extra"] == []


def test_queue_blocked_md_stays_unverifiable_on_out_of_band_writers(
    tmp_path: Path,
) -> None:
    """1b closed watchdog.py's mode-5 orphan write (now threads `ledger=`) AND
    retro_gate.py's bare `open(..., "a")` (now routes through `ledger_append_text()`).
    Three out-of-band instruction-text writers remain (prose, not code — unfixable
    in-scope): templates.py's hand-write teaching (create side), retro_gate.py:479's
    `rm` teaching (delete side — 1b-2 fix1 delete-side scan), and watchdog.py:426's
    mode-6 give-up-path `touch` teaching (create side — 1b-2 fix2 target-closed scan;
    the judgment was already UNVERIFIABLE, the writer list is just honest now)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    assert "queue.BLOCKED.md" in ledger.UNVERIFIABLE_KINDS
    assert "queue.BLOCKED.md" not in ledger.COVERED_KINDS
    assert len(ledger.UNVERIFIABLE_KINDS["queue.BLOCKED.md"]) == 3
    path = home / project / "queue" / f"{task}.BLOCKED.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger.ledger_write_text(path, "# blocked", ledger=_ref(home, project, task, "queue.BLOCKED.md"))
    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["queue.BLOCKED.md"]
    assert kind_report["state"] == ledger.STATE_UNVERIFIABLE
    assert kind_report["extra"] == []
    assert kind_report["uncovered_writers"]


def test_ack_worktree_is_covered_after_worktree_gc_1b_fix(tmp_path: Path) -> None:
    """1b closed worktree.py's GC reclaim path — both call sites now route through
    `ledger.ledger_unlink(..., ledger=_lref(cfg, proj, task, "ack.worktree"))`, so
    `ack.worktree`'s delete side is no longer uncovered."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    assert "ack.worktree" in ledger.COVERED_KINDS
    assert "ack.worktree" not in ledger.UNVERIFIABLE_KINDS
    path = home / project / "ack" / f"{task}.worktree"
    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "ack.worktree"))
    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["ack.worktree"]
    assert kind_report["state"] == ledger.STATE_OK
    assert kind_report["extra"] == []


def test_queue_singlepane_demoted_unverifiable_by_stale_spawn_rm_teaching(tmp_path: Path) -> None:
    """1b closed gc_singlepane.py's `_quarantine()` gap (that facade fix stands), but
    1b-2 fix1's delete-side instruction-text scan found a DIFFERENT uncovered writer:
    watchdog.py:923 (`_mark_stale_spawn`, live mode-5) teaches the operator/AI a bare
    `rm <queue/task.singlepane>` — per AC-1 any single uncovered possible writer keeps
    the WHOLE kind UNVERIFIABLE, even on a perfectly clean facade round-trip (mirrors
    the queue.uri pin above)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    assert "queue.singlepane" not in ledger.COVERED_KINDS
    assert "watchdog.py:923" in ledger.UNVERIFIABLE_KINDS["queue.singlepane"][0]
    path = home / project / "queue" / f"{task}.singlepane"
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger.ledger_write_text(path, "v1", ledger=_ref(home, project, task, "queue.singlepane"))
    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["queue.singlepane"]
    assert kind_report["state"] == ledger.STATE_UNVERIFIABLE
    assert kind_report["extra"] == []
    assert kind_report["uncovered_writers"]


def test_batch_fanin_triggered_is_covered_after_watchdog_1b_fix(tmp_path: Path) -> None:
    """1b closed BOTH of watchdog.py's `_fanin_triggered` call sites — mode 3's
    `atomic_create` (:219) and mode 2's stale-heartbeat `.unlink()` (:180) both now
    thread `ledger=_lref(cfg, project, batch_id, "batch.fanin_triggered")`."""
    home = tmp_path / "handoff"
    project, batch_id = "demo", "b1"
    assert "batch.fanin_triggered" in ledger.COVERED_KINDS
    assert "batch.fanin_triggered" not in ledger.UNVERIFIABLE_KINDS
    path = home / project / "batches" / batch_id / "_fanin_triggered"
    atomic.atomic_create(path, ledger=_ref(home, project, batch_id, "batch.fanin_triggered"))
    report = ledger.verify(home, project, batch_id)
    kind_report = report["kinds"]["batch.fanin_triggered"]
    assert kind_report["state"] == ledger.STATE_OK
    assert kind_report["extra"] == []


def test_batch_corrupted_and_fanin_env_are_covered_after_watchdog_1b_fix() -> None:
    """1b closed both watchdog.py gaps: `scan_batch` now threads `cfg=cfg` into
    `dump.load_manifest`, and `_dump_degraded_fan_in` now threads `ledger=` into its
    `dump.write_role_env` call — both kinds have no remaining uncovered writer."""
    for kind in ("batch.corrupted", "batch.fanin_env"):
        assert kind in ledger.COVERED_KINDS
        assert kind not in ledger.UNVERIFIABLE_KINDS


# ─── P1-alpha/beta (fix3): instruction-text writers + a non-dump python module the ──
# census's original write-surface scan structurally could not see — grep only finds
# python call sites, never (a) prose that TEACHES a session/operator a bare shell
# command, nor (b) python modules outside dump.py/spawn.py that write an in-scope kind
# directly. Both are real writers of already in-scope kinds; per AC-1 either forces the
# whole kind UNVERIFIABLE, even on a perfectly clean facade round-trip.


def test_queue_done_stays_unverifiable_on_the_two_remaining_out_of_band_writers(
    tmp_path: Path,
) -> None:
    """1b closed codex_audit.py's succession_relay gap — it now routes
    `done_path.write_text(...)` through `ledger.ledger_write_text(..., ledger=_lref(cfg,
    project, predecessor_task, "queue.done"))`. The other two writers are out-of-band
    instruction text (templates.py:338 / retro_gate.py:459 both teach a bare `touch`) —
    prose, not code, unfixable in-scope — so `queue.done` stays UNVERIFIABLE on those
    TWO remaining writers, down from three before 1b."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    assert "queue.done" in ledger.UNVERIFIABLE_KINDS
    assert "queue.done" not in ledger.COVERED_KINDS
    assert len(ledger.UNVERIFIABLE_KINDS["queue.done"]) == 2
    path = home / project / "queue" / f"{task}.done"
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger.ledger_touch(path, ledger=_ref(home, project, task, "queue.done"))
    report = ledger.verify(home, project, task)
    kind_report = report["kinds"]["queue.done"]
    assert kind_report["state"] == ledger.STATE_UNVERIFIABLE
    assert kind_report["extra"] == []
    assert kind_report["uncovered_writers"]


def test_batch_sub_blocked_is_unverifiable_out_of_band_watchdog_recovery_instructions(
    tmp_path: Path,
) -> None:
    """P1-beta: watchdog.py:251's mode-4 (529-suspected) recovery text teaches an
    operator/AI session `touch {batch_dir}/{sub_id}.blocked` as the designed give-up path
    that triggers degraded fan-in — an out-of-band writer of an in-scope kind, structurally
    identical to templates.py's BLOCKED.md/heartbeat prose (fix1/fix2), just not caught
    until this census re-scan."""
    home = tmp_path / "handoff"
    project, batch_id, sub_id = "demo", "b1", "s1"
    assert "batch.sub.blocked" in ledger.UNVERIFIABLE_KINDS
    assert "batch.sub.blocked" not in ledger.COVERED_KINDS
    path = home / project / "batches" / batch_id / f"{sub_id}.blocked"
    atomic.write_with_fsync(path, "v1", ledger=_ref(home, project, sub_id, "batch.sub.blocked"))
    report = ledger.verify(home, project, sub_id)
    kind_report = report["kinds"]["batch.sub.blocked"]
    assert kind_report["state"] == ledger.STATE_UNVERIFIABLE
    assert kind_report["extra"] == []
    assert kind_report["uncovered_writers"]


# ─── fault injection: ledger/ read-only ──────────────────────────────────────────


def test_readonly_ledger_dir_falls_back_to_spool_without_blocking_write(
    tmp_path: Path, capsys
) -> None:
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    # Readiness probe pre-creates ledger-state/ FIRST (as it would at config-load time,
    # before the project ever entered ledger_shadow_projects for real) — the append-
    # failure path is forbidden from doing this itself (§3.1), so the fixture must.
    assert ledger.ensure_spool_ready(home, project)[0] is True
    ledger_dir = home / project / "ledger"
    ledger_dir.mkdir(parents=True)
    os.chmod(ledger_dir, stat.S_IRUSR | stat.S_IXUSR)  # read+exec only, no write

    try:
        path = home / project / "ack" / f"{task}.queued"
        # The PRIMARY write must succeed regardless of the ledger being unwritable
        # (fail-open is absolute — this is the whole point of a shadow observer).
        atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "ack.queued"))
        assert path.read_text() == "v1"

        spool_path = ledger._spool_path(home, project)
        assert spool_path.exists(), "append failure must fall back to the structured spool"
        spool_entries = spool_path.read_text(encoding="utf-8").strip().splitlines()
        assert len(spool_entries) >= 1
        entry = json.loads(spool_entries[0])
        assert entry["task"] == task

        report = ledger.verify(home, project, task)
        assert report["spool_entries"] >= 1
        # DEGRADED, never a false OK, even though there happens to be no discrepancy yet
        # (the ledger file itself never got the event) — spool activity alone must gate it.
        assert report["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED

        # P2-5: the append-failure path must WARN on stderr (AC-1's "spool+WARN" pair) —
        # not swallow the failure entirely, and not print it to stdout (which a CLI
        # consumer piping `handoff dump`'s stdout could misinterpret as protocol output).
        captured = capsys.readouterr()
        assert "append failed" in captured.err
        assert captured.out == "" or "append failed" not in captured.out
    finally:
        os.chmod(ledger_dir, stat.S_IRWXU)  # restore so tmp_path cleanup can rmtree it


# ─── readiness probe / fail-closed ────────────────────────────────────────────────


def test_probe_is_pid_scoped_and_survives_a_stale_foreign_pid_probe_file(tmp_path: Path) -> None:
    """P2-6 fix: the readiness probe must use a PID-scoped filename (not the old fixed
    ``.probe``) so two processes racing the probe at the same moment never collide on the
    same name — a leftover probe file from a DIFFERENT (e.g. crashed) process must not be
    touched, and our own probe file must be cleaned up (no litter)."""
    home = tmp_path / "handoff"
    project = "demo"
    d = ledger.state_dir(home, project)
    d.mkdir(parents=True)
    stale = d / f".probe.{os.getpid() + 1}"  # simulates a different process's probe
    stale.write_text("stale-from-another-process", encoding="utf-8")

    ok, reason = ledger.ensure_spool_ready(home, project)
    assert ok is True, reason
    assert stale.read_text(encoding="utf-8") == "stale-from-another-process"  # untouched
    leftover = [p for p in d.iterdir() if p.name.startswith(".probe") and p.name != stale.name]
    assert leftover == []  # our own probe file was cleaned up, no litter


def test_probe_failure_disables_double_write_fail_closed(tmp_path: Path, capsys) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    # Occupy the ledger-state/ path with a FILE so mkdir(parents=True) fails.
    project_dir = home / project
    project_dir.mkdir(parents=True)
    (project_dir / "ledger-state").write_text("not a directory", encoding="utf-8")

    ok, reason = ledger.ensure_spool_ready(home, project)
    assert ok is False
    assert "not writable" in reason or "ledger-state" in reason

    assert ledger.is_spool_ready_cached(home, project) is False
    captured = capsys.readouterr()
    # P2-5: the readiness-probe WARN must go to stderr, not stdout (a CLI consumer piping
    # `handoff dump`'s stdout could otherwise misinterpret it as protocol output).
    assert "readiness probe failed" in captured.err
    assert "readiness probe failed" not in captured.out
    # cached call above already printed once; a second call must NOT re-print (memoized).
    assert ledger.is_spool_ready_cached(home, project) is False
    assert capsys.readouterr().err == ""  # no re-print on the memoized second call


def test_probe_failure_never_blocks_the_primary_write(tmp_path: Path) -> None:
    from handoff_fanout import config as _config
    from handoff_fanout import dump

    home = tmp_path / "handoff"
    project = "demo"
    project_dir = home / project
    project_dir.mkdir(parents=True)
    (project_dir / "ledger-state").write_text("occupied", encoding="utf-8")

    cfg = _config.Config(home=home, ledger_shadow_projects=[project])
    ref = dump._lref(cfg, project, "t1", "queue.uri")
    assert ref is None  # fail-closed: probe failed, so the write-site gets no ledger ref

    # And the primary write still works fine with ref=None.
    path = home / project / "queue" / "t1.uri"
    atomic.atomic_replace(path, "v1", ledger=ref)
    assert path.read_text() == "v1"


# ─── "append failure path never does the first mkdir" negative assertion ────────


def test_spool_record_never_mkdirs_ledger_state_for_the_first_time(tmp_path: Path) -> None:
    """§3.1: the append-failure path must NEVER create ``ledger-state/`` itself — only
    :func:`ensure_spool_ready` (the readiness-probe path) is allowed to. If the state dir
    was never pre-created, a failed append must be silently dropped, not conjure the dir."""
    home = tmp_path / "handoff"
    project = "demo"
    ledger_dir = home / project / "ledger"
    ledger_dir.mkdir(parents=True)
    os.chmod(ledger_dir, stat.S_IRUSR | stat.S_IXUSR)

    try:
        assert not ledger.state_dir(home, project).exists()
        ref = _ref(home, project, "t1", "queue.uri")
        # Directly exercise the low-level append (bypassing is_spool_ready_cached, which
        # a real caller would have consulted first — this isolates the negative assertion
        # to _spool_record itself).
        ledger.record(
            ref, home / project / "queue" / "t1.uri", op=ledger.OP_UPDATE, content_hash="x"
        )
        assert not ledger.state_dir(home, project).exists(), (
            "the append-failure path mkdir'd ledger-state/ on its own — forbidden by design "
            "§3.1 (the readiness probe owns first-creation, not the failure handler)"
        )
    finally:
        os.chmod(ledger_dir, stat.S_IRWXU)


# ─── spool overflow -> sticky marker ──────────────────────────────────────────────


def test_spool_overflow_marks_sticky_and_verify_never_ok(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    ledger.ensure_spool_ready(home, project)
    monkeypatch.setattr(ledger, "MAX_SPOOL_ENTRIES", 3)

    for i in range(5):
        ledger._spool_record(home, project, task=f"t{i}", relpath=f"queue/t{i}.uri", err="boom")

    marker = ledger.overflow_marker_path(home, project)
    assert marker.exists()
    spool_lines = ledger._spool_path(home, project).read_text(encoding="utf-8").strip().splitlines()
    assert len(spool_lines) == 3  # capped, never grew past MAX_SPOOL_ENTRIES

    # Any covered kind under this project must never report OK while overflow is sticky —
    # even a task with ZERO ledger/spool history of its own is tainted (design: verify
    # "遇 marker 无法精确归因时相关 task/window 至少报 DEGRADED 不得 OK").
    path = home / project / "ack" / "fresh-task.queued"
    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, "fresh-task", "ack.queued"))
    report = ledger.verify(home, project, "fresh-task")
    assert report["spool_overflow"] is True
    assert report["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED


# ─── epoch id ──────────────────────────────────────────────────────────────────────


def test_verify_output_always_carries_epoch_id(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    report = ledger.verify(home, "demo", "never-touched-task")
    assert "epoch" in report
    assert isinstance(report["epoch"], int)
    assert report["epoch"] == 0  # 1a never bumps it — no sweep exists yet

    state_dir = ledger.state_dir(home, "demo")
    state_dir.mkdir(parents=True)
    (state_dir / "epoch").write_text("7", encoding="utf-8")
    report2 = ledger.verify(home, "demo", "never-touched-task")
    assert report2["epoch"] == 7


# ─── torn tail line ──────────────────────────────────────────────────────────────


def test_torn_tail_line_is_tolerated(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    ref = _ref(home, project, "t1", "queue.uri")
    ledger.record(ref, home / project / "queue" / "t1.uri", op=ledger.OP_UPDATE, content_hash="aaa")

    path = ledger.ledger_path(home, project)
    with path.open("ab") as fh:
        fh.write(b'{"schema":1,"event_id":"deadbeef","task":"t1","kind":"queue.uri"')  # truncated

    state, torn, corrupt = ledger.replay(home, project)
    assert torn is True
    assert corrupt == 1  # P1-D: corrupt_lines counts a torn tail too (torn_tail ⊆ corrupt_lines>0)
    assert state["demo/queue/t1.uri"]["content_hash"] == "aaa"  # the earlier good line survives


def test_torn_line_not_at_tail_is_skipped_without_raising(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    path = ledger.ledger_path(home, project)
    path.parent.mkdir(parents=True)
    path.write_bytes(
        b'{"garbled\n'
        b'{"schema":1,"event_id":"e2","task":"t1","kind":"queue.uri","op":"update",'
        b'"sidecar_relpath":"demo/queue/t1.uri","content_hash":"bbb"}\n'
    )
    state, torn, corrupt = ledger.replay(home, project)
    assert torn is False  # only a TAIL parse failure sets torn_tail
    # P1-D fix: a mid-file corrupt line is NOT torn_tail, but it must still be counted —
    # previously this signal was lost entirely ("defensively skipped"), letting the
    # neighboring good event's verify report a false OK (see the verify-level assertion
    # in test_mid_file_corrupt_line_degrades_verify_for_the_whole_project below).
    assert corrupt == 1
    assert state["demo/queue/t1.uri"]["content_hash"] == "bbb"


def test_mid_file_corrupt_line_degrades_verify_for_the_whole_project(tmp_path: Path) -> None:
    """P1-D read side: a corrupt line NOT at the tail (sandwiched between two good lines)
    must degrade verify — for the CORRUPTED task's own kind, AND (mirroring how
    spool_overflow already taints project-wide, since 1a has no rotation/windowing yet —
    a single growing events.jsonl per project) for a task that never appears anywhere near
    the corrupt line. Before this fix, a mid-file corrupt line was 'defensively skipped'
    with zero signal, so BOTH of these could false-report OK."""
    home = tmp_path / "handoff"
    project = "demo"
    ref = _ref(home, project, "t1", "ack.queued")
    ledger.record(ref, home / project / "ack" / "t1.queued", op=ledger.OP_UPDATE, content_hash="aaa")

    path = ledger.ledger_path(home, project)
    with path.open("ab") as fh:
        fh.write(b"{not even close to json}\n")  # sandwiched corrupt line, not the tail

    ref2 = _ref(home, project, "t2", "ack.queued")
    ledger.record(ref2, home / project / "ack" / "t2.queued", op=ledger.OP_UPDATE, content_hash="bbb")

    # The neighboring task (t2) — its own ledger/actual agree perfectly — must NOT report a
    # false OK just because the corruption sits between its line and t1's.
    report_t2 = ledger.verify(home, project, "t2")
    assert report_t2["corrupt_lines"] == 1
    assert report_t2["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED

    # A completely unrelated, never-touched task in the SAME project is tainted too (1a's
    # events.jsonl has no rotation — the whole file is the "window" — same precedent as
    # the spool_overflow sticky-marker test above).
    report_fresh = ledger.verify(home, project, "never-touched")
    assert report_fresh["corrupt_lines"] == 1
    assert report_fresh["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED


# ─── short write does not glue two events together ───────────────────────────────


def test_short_write_is_spooled_and_the_next_append_never_glues_onto_it(
    tmp_path: Path, monkeypatch
) -> None:
    """P1-D write side / P1-gamma (fix3): a short ``os.write`` on the O_APPEND ledger fd
    must be sealed with a trailing newline (never ``ftruncate`` — see P1-gamma below) so a
    SUBSEQUENT good append lands as its own clean, parseable line — never glued onto
    leftover partial bytes from the short write (which would corrupt/mask the adjacent
    good event)."""
    home = tmp_path / "handoff"
    project = "demo"
    assert ledger.ensure_spool_ready(home, project)[0] is True  # probe pre-creates ledger-state/
    real_write = os.write
    calls = {"n": 0}

    def flaky_write(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_write(fd, data[: len(data) // 2])  # simulate a short write
        return real_write(fd, data)

    monkeypatch.setattr(ledger.os, "write", flaky_write)
    monkeypatch.setattr(
        ledger.os, "ftruncate", lambda fd, size: (_ for _ in ()).throw(AssertionError("ftruncate must never be called (P1-gamma)"))
    )

    ref1 = _ref(home, project, "t1", "ack.queued")
    ledger.record(ref1, home / project / "ack" / "t1.queued", op=ledger.OP_UPDATE, content_hash="aaa")

    # The short write must have been spooled (fail-open, but auditable) — never silently
    # lost — and sealed with a trailing newline (P1-gamma: ftruncate is never attempted).
    spool_path = ledger._spool_path(home, project)
    assert spool_path.exists()
    spool_entries = [json.loads(x) for x in spool_path.read_text(encoding="utf-8").strip().splitlines()]
    assert any("short write" in e["err"] for e in spool_entries)
    assert any("sealed-with-newline" in e["err"] for e in spool_entries)

    ref2 = _ref(home, project, "t2", "ack.queued")
    ledger.record(ref2, home / project / "ack" / "t2.queued", op=ledger.OP_UPDATE, content_hash="bbb")

    # The second (real, un-flaky) append must land as its OWN clean, parseable line — not
    # glued onto whatever partial bytes the short write left behind. The sealed partial
    # line is itself still unparseable (P1-gamma: there is no more ftruncate to erase it),
    # but it is ISOLATED by its own trailing newline — exactly one corrupt line, never
    # glued onto t2's line before or after it.
    state, torn, corrupt = ledger.replay(home, project)
    assert corrupt == 1
    assert torn is False
    assert state["demo/ack/t2.queued"]["content_hash"] == "bbb"


def test_seal_never_truncates_a_concurrent_appenders_already_committed_line(
    tmp_path: Path, monkeypatch
) -> None:
    """P1-gamma regression: the OLD seal computed ``current_size - written`` and
    ``ftruncate``'d to it, reasoning that a single ``os.write`` on an ``O_APPEND`` fd is
    "atomically positioned at whatever was EOF the instant it ran". That is true for OUR
    write, but the ``fstat()`` feeding the truncate runs AFTER our (short) write returns —
    if another process (dump/spawn/watchdog, all O_APPEND-ing the SAME events.jsonl) lands
    its own fully-formed, already-committed line in that window, ``fstat()`` reports a size
    that includes THEIR bytes too, and ``ftruncate(fd, current_size - written)`` chops the
    last ``written`` bytes off the file — which are now the tail of THEIR line, destroying
    a committed event with no trace. The fix abandons ftruncate entirely: nothing is EVER
    deleted from the file once written. This test proves both halves: (1) ftruncate is
    never invoked, and (2) the concurrent process's committed bytes are still physically
    present in events.jsonl afterward (file size only grows) — the merged span is caught
    as a corrupt line by replay()'s honest corrupt_lines/DEGRADED channel rather than
    being silently destroyed."""
    home = tmp_path / "handoff"
    project = "demo"
    assert ledger.ensure_spool_ready(home, project)[0] is True
    path = ledger.ledger_path(home, project)
    real_write = os.write
    calls = {"n": 0}

    concurrent_event = {
        "schema": 1,
        "event_id": "11111111-1111-1111-1111-111111111111",
        "ts": "2026-01-01T00:00:00.000000Z",
        "task": "concurrent",
        "kind": "ack.queued",
        "op": ledger.OP_UPDATE,
        "sidecar_relpath": f"{project}/ack/concurrent.queued",
        "content_hash": "ccc",
        "payload_ptr": f"{project}/ack/concurrent.queued",
        "writer": "other-process",
        "pid": 999999,
        "source": "python",
    }
    concurrent_line = (json.dumps(concurrent_event, sort_keys=True) + "\n").encode("utf-8")

    def flaky_write(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            written = real_write(fd, data[: len(data) // 2])  # our short write lands first
            # Simulate a DIFFERENT process's O_APPEND append landing on the SAME file in
            # the window between our short write returning and our seal step running.
            fd2 = os.open(str(path), os.O_WRONLY | os.O_APPEND)
            try:
                real_write(fd2, concurrent_line)
            finally:
                os.close(fd2)
            return written
        return real_write(fd, data)  # the seal's newline write

    monkeypatch.setattr(ledger.os, "write", flaky_write)
    monkeypatch.setattr(
        ledger.os, "ftruncate", lambda fd, size: (_ for _ in ()).throw(AssertionError("ftruncate must never be called (P1-gamma)"))
    )

    ref1 = _ref(home, project, "t1", "ack.queued")
    ledger.record(ref1, home / project / "ack" / "t1.queued", op=ledger.OP_UPDATE, content_hash="aaa")

    # The concurrent process's raw bytes must still be on disk — never truncated away.
    raw = path.read_bytes()
    assert concurrent_line.rstrip(b"\n") in raw

    # verify() must never claim OK for a project carrying this corruption (the honest
    # corrupt_lines/DEGRADED channel, not a silent false-clean report).
    report = ledger.verify(home, project, "t1")
    assert report["corrupt_lines"] >= 1
    assert report["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED


# ─── concurrent interleaved appends ──────────────────────────────────────────────


def test_concurrent_appends_all_land_and_parse(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    n_threads, per_thread = 8, 25

    def worker(idx: int) -> None:
        for i in range(per_thread):
            ref = _ref(home, project, f"t{idx}", "queue.uri", writer=f"w{idx}")
            ledger.record(
                ref,
                home / project / "queue" / f"t{idx}.uri",
                op=ledger.OP_UPDATE,
                content_hash=f"h{idx}-{i}",
            )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    state, torn, corrupt = ledger.replay(home, project)
    assert torn is False
    assert corrupt == 0
    # last-write-wins per relpath: each thread's OWN relpath (t{idx}.uri) must end on
    # that thread's LAST value — proving no event was corrupted/interleaved mid-line.
    for idx in range(n_threads):
        assert state[f"demo/queue/t{idx}.uri"]["content_hash"] == f"h{idx}-{per_thread - 1}"

    # every appended line parses (no torn line anywhere except possibly the true tail,
    # which is asserted False above) and the total count matches exactly.
    events = ledger.tail(home, project, n=10_000)
    assert len(events) == n_threads * per_thread


# ─── secret-scan redaction ────────────────────────────────────────────────────────


def test_secret_scan_redacts_bearer_token_in_delete_reason(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    ref = _ref(home, "demo", "t1", "queue.uri")
    ledger.record(
        ref,
        home / "demo" / "queue" / "t1.uri",
        op=ledger.OP_DELETE,
        content_hash=None,
        delete_reason="Authorization: Bearer abcdef0123456789abcdef",
    )
    events = ledger.tail(home, "demo", 10)
    assert "Bearer" not in json.dumps(events)
    assert events[0]["delete_reason"] == "[redacted:secret-scan]"


def test_secret_scan_redacts_writer_field_not_just_delete_reason(tmp_path: Path) -> None:
    """P1-2 fix: a secret-shaped value in ``writer`` (or ``kind``) must not leak in
    plaintext just because the OLD code only ever redacted ``delete_reason`` — a hit on
    ANY field must downgrade the whole event (kind + writer + delete_reason) to a
    redacted placeholder, matching design §3.1's "命中拒记 payload"."""
    home = tmp_path / "handoff"
    secret = "sk-abcdefghijklmnopqrstuvwx"  # matches the sk-... secret pattern
    ref = ledger.LedgerWrite(
        home=home, project="demo", task="t1", kind="queue.uri", writer=secret
    )
    ledger.record(
        ref, home / "demo" / "queue" / "t1.uri", op=ledger.OP_UPDATE, content_hash="aaa"
    )
    events = ledger.tail(home, "demo", 10)
    assert secret not in json.dumps(events)
    assert events[0]["writer"] == "[redacted:secret-scan]"
    assert events[0]["kind"] == "[redacted:secret-scan]"
    # content_hash / relpath are unaffected — only the caller-controlled string fields
    # (kind/writer/delete_reason) are ever secret-scanned (payload is already minimized).
    assert events[0]["content_hash"] == "aaa"


# ─── P1-1: record() is a fail-open boundary for its own event construction ───────


def test_record_never_raises_on_unserializable_content_hash(tmp_path: Path, capsys) -> None:
    """A caller-supplied field that turns out to not be JSON-serializable (here:
    ``content_hash`` — typed ``str | None`` but nothing enforces that at runtime) must
    degrade to the spool + a stderr WARN, never raise into the caller (design §3.1:
    "append 任何异常绝不阻断主流程" — that guarantee must hold for exceptions raised
    during EVENT CONSTRUCTION, not just the final ``os.write``)."""
    home = tmp_path / "handoff"
    project = "demo"
    assert ledger.ensure_spool_ready(home, project)[0] is True
    ref = _ref(home, project, "t1", "queue.md")

    class _Unserializable:
        def __repr__(self) -> str:
            return "<unserializable>"

    ledger.record(
        ref,
        home / project / "queue" / "t1.md",
        op=ledger.OP_UPDATE,
        content_hash=_Unserializable(),  # type: ignore[arg-type]
    )
    # No exception propagated (the test itself not raising IS half the assertion) — and
    # the failure landed in the spool + WARNed on stderr, per the same AC-1 "spool+WARN"
    # contract as a plain append failure.
    spool_path = ledger._spool_path(home, project)
    assert spool_path.exists()
    spool_entries = spool_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(spool_entries) == 1
    entry = json.loads(spool_entries[0])
    assert entry["task"] == "t1"
    assert "event construction failed" in entry["err"]
    assert "event construction failed" in capsys.readouterr().err
    # And the ledger file itself never got a malformed/partial line.
    assert not ledger.ledger_path(home, project).exists()


# ─── temp-path normalization (census §2) ─────────────────────────────────────────


def test_atomic_replace_temp_file_never_counted_as_extra(tmp_path: Path) -> None:
    # ack.queued, not queue.uri/queue.md: this test exercises the covered-kind
    # extra-computation branch specifically (the UNVERIFIABLE kinds always report
    # extra=[] unconditionally, which would make this assertion pass vacuously).
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    adir = home / project / "ack"
    adir.mkdir(parents=True)
    # Simulate a leftover temp file from a crashed atomic_replace (never cleaned up).
    (adir / f".{task}.queued.tmp.12345.6789").write_text("partial", encoding="utf-8")
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.queued"]["extra"] == []


# ─── config.json ledger_shadow_projects (fail-closed / DEFAULT-OFF) ──────────────


def test_config_ledger_shadow_projects_default_off(tmp_path: Path) -> None:
    from handoff_fanout import config as _config

    (tmp_path / "config.json").write_text("{}")
    cfg = _config.load(home=tmp_path)
    assert cfg.ledger_shadow_projects == []
    assert cfg.ledger_enabled_for("any-project") is False


def test_config_ledger_shadow_projects_explicit_list(tmp_path: Path) -> None:
    from handoff_fanout import config as _config

    (tmp_path / "config.json").write_text('{"ledger_shadow_projects": ["handoff-fanout"]}')
    cfg = _config.load(home=tmp_path)
    assert cfg.ledger_enabled_for("handoff-fanout") is True
    assert cfg.ledger_enabled_for("other-project") is False


def test_config_ledger_shadow_projects_typo_string_fails_closed(tmp_path: Path) -> None:
    """A bare-string typo (``"handoff-fanout"`` instead of ``["handoff-fanout"]``) must
    NEVER iterate into characters (the mandate-parser footgun) — fail closed to []."""
    from handoff_fanout import config as _config

    (tmp_path / "config.json").write_text('{"ledger_shadow_projects": "handoff-fanout"}')
    cfg = _config.load(home=tmp_path)
    assert cfg.ledger_shadow_projects == []


def test_config_ledger_shadow_projects_corrupt_config_fails_closed(tmp_path: Path) -> None:
    from handoff_fanout import config as _config

    (tmp_path / "config.json").write_text("{not valid json")
    cfg = _config.load(home=tmp_path)
    assert cfg.ledger_shadow_projects == []
    assert cfg.ledger_enabled_for("handoff-fanout") is False


# ─── `handoff ledger` CLI ──────────────────────────────────────────────────────────


def test_cli_probe_verify_tail_roundtrip(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))

    assert ledger.main(["probe", "--project", "demo"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("OK:")

    ref = _ref(home, "demo", "t1", "queue.uri")
    ledger.record(ref, home / "demo" / "queue" / "t1.uri", op=ledger.OP_UPDATE, content_hash="aaa")

    rc = ledger.main(["verify", "--project", "demo", "--task", "t1"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["task"] == "t1"
    assert "epoch" in report

    rc = ledger.main(["tail", "--project", "demo", "-n", "5"])
    assert rc == 0
    lines = [json.loads(x) for x in capsys.readouterr().out.strip().splitlines()]
    assert len(lines) == 1
    assert lines[0]["kind"] == "queue.uri"


def test_cli_append_refuses_when_project_not_shadow_enabled(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """P2-7 fix: without config.json opting the project into ledger_shadow_projects,
    `handoff ledger append` must REFUSE — any session on the box could otherwise forge an
    arbitrary event for a project that never enabled the shadow ledger and flip `verify`'s
    three-state report for it."""
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    # No config.json at all -> ledger_shadow_projects defaults to [] (fail-closed).
    rc = ledger.main(
        [
            "append",
            "--project", "demo",
            "--task", "t1",
            "--kind", "queue.uri",
            "--op", "update",
            "--relpath", "demo/queue/t1.uri",
            "--content-hash", "deadbeef",
        ]
    )
    assert rc == 1
    assert "refused" in capsys.readouterr().err
    assert ledger.tail(home, "demo", 10) == []  # nothing was forged


def test_cli_append_succeeds_when_project_shadow_enabled_and_forces_manual_source(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")

    rc = ledger.main(
        [
            "append",
            "--project", "demo",
            "--task", "t1",
            "--kind", "queue.uri",
            "--op", "update",
            "--relpath", "demo/queue/t1.uri",
            "--content-hash", "deadbeef",
        ]
    )
    assert rc == 0
    events = ledger.tail(home, "demo", 10)
    assert events[0]["writer"] == "cli-manual"
    assert events[0]["content_hash"] == "deadbeef"
    # Forced regardless of caller intent — even if a future caller tried to spoof
    # `source: "python"`, the CLI handler hardcodes "cli-manual" (see LedgerWrite build).
    assert events[0]["source"] == "cli-manual"

    report = ledger.verify(home, "demo", "t1")
    # P2-7: visible, but does not change the (queue.uri is UNVERIFIABLE regardless) state.
    assert report["manual_events"] == 1


def test_cli_append_rejects_source_and_writer_outside_whitelist(
    tmp_path: Path, monkeypatch
) -> None:
    """1b-2: ``--source``/``--writer`` are CLOSED argparse whitelists — "python" (and any
    free string) must be rejected at the parser layer (SystemExit 2), never recorded. The
    anti-forgery invariant: ``source: "python"`` stays reserved for the real facade
    chokepoints; the CLI can only ever claim cli-manual or bash-launcher provenance."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")

    base = [
        "append",
        "--project", "demo",
        "--task", "t1",
        "--kind", "ack.spawned",
        "--op", "create",
        "--relpath", "demo/ack/t1.spawned",
    ]
    for extra in (
        ["--source", "python"],          # reserved for the real facades — must be unclaimable
        ["--source", "anything-else"],
        ["--writer", "python"],
        ["--writer", "dump.py"],
    ):
        with pytest.raises(SystemExit) as exc:
            ledger.main(base + extra)
        assert exc.value.code == 2, extra
    assert ledger.tail(home, "demo", 10) == []  # nothing was recorded by any rejected call


def test_node_extension_kinds_registered_and_covered() -> None:
    """1b-3 (census "node 写点表"): the two §6c sidecars the VS Code extension writes are
    censused kinds with closed writer sets — extension.ts is the sole create/update
    writer (instrumented via the CLI), reclaim.py's consume-deletes route through
    ledger_unlink, host_pid is never deleted (prune.py excludes the reclaim protocol)."""
    for kind in ("ack.reclaim_ack", "ack.host_pid"):
        assert kind in ledger.COVERED_KINDS
        assert kind not in ledger.UNVERIFIABLE_KINDS
    assert ledger._KIND_FILE["ack.reclaim_ack"] == ("ack", "{task}.reclaim_ack.json")
    assert ledger._KIND_FILE["ack.host_pid"] == ("ack", "{task}.host_pid.json")


def test_enumerate_tasks_reverses_node_extension_sidecars(tmp_path: Path) -> None:
    """A task whose ONLY breadcrumb is a node-written §6c sidecar must still enumerate
    (verify --all covers it; baseline can backfill it) — and the reclaim_pending.json
    producer state file must NOT enumerate (uncensused, census bucket ④)."""
    home = tmp_path / "handoff"
    ack = home / "demo" / "ack"
    ack.mkdir(parents=True)
    (ack / "t-pid.host_pid.json").write_text("{}\n", encoding="utf-8")
    (ack / "t-ack.reclaim_ack.json").write_text("{}\n", encoding="utf-8")
    (ack / "t-pending.reclaim_pending.json").write_text("{}\n", encoding="utf-8")
    assert ledger._enumerate_tasks(home, "demo") == {"t-pid", "t-ack"}


def test_cli_append_vscode_extension_event_verifies_ok(tmp_path: Path, monkeypatch) -> None:
    """1b-3 extension contract end-to-end (CLI side): the whitelisted machine identity
    ``--source vscode-extension --writer extension.ts`` lands on the event, is NOT
    counted as a hand-forged manual event, and a hash-matching on-disk sidecar verifies
    the kind OK."""
    home = tmp_path / "handoff"
    ack = home / "demo" / "ack"
    ack.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")

    data = b'{"pid": 4242}\n'
    (ack / "t1.host_pid.json").write_bytes(data)
    rc = ledger.main(
        [
            "append",
            "--project", "demo",
            "--task", "t1",
            "--kind", "ack.host_pid",
            "--op", "create",
            "--relpath", "demo/ack/t1.host_pid.json",
            "--source", "vscode-extension",
            "--writer", "extension.ts",
            "--content-hash", ledger.content_hash16(data),
        ]
    )
    assert rc == 0
    events = ledger.tail(home, "demo", 10)
    assert events[0]["source"] == "vscode-extension"
    assert events[0]["writer"] == "extension.ts"

    report = ledger.verify(home, "demo", "t1")
    assert report["manual_events"] == 0  # machine identity, not a hand-forged event
    assert report["events_by_source"] == {"vscode-extension": 1}
    assert report["kinds"]["ack.host_pid"]["state"] == ledger.STATE_OK


def test_cli_append_bash_launcher_source_writer_and_delete_reason(
    tmp_path: Path, monkeypatch
) -> None:
    """1b-2 launcher contract: ``--source bash-launcher --writer auto-continue.sh`` (the
    whitelisted machine identity) + ``--delete-reason`` (mv tombstone semantics) all land
    on the event; a bash-launcher event is NOT counted as a manual (hand-forged) event."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")

    rc = ledger.main(
        [
            "append",
            "--project", "demo",
            "--task", "t1",
            "--kind", "queue.uri",
            "--op", "delete",
            "--relpath", "demo/queue/t1.uri",
            "--content-hash", "deadbeefdeadbeef",
            "--source", "bash-launcher",
            "--writer", "auto-continue.sh",
            "--delete-reason", "mv-to-launched(dispatch-claim)",
        ]
    )
    assert rc == 0
    events = ledger.tail(home, "demo", 10)
    assert events[0]["source"] == "bash-launcher"
    assert events[0]["writer"] == "auto-continue.sh"
    assert events[0]["delete_reason"] == "mv-to-launched(dispatch-claim)"
    assert events[0]["op"] == "delete"

    report = ledger.verify(home, "demo", "t1")
    assert report["manual_events"] == 0  # machine provenance ≠ hand-forged


def test_cli_append_default_path_has_no_delete_reason_key(
    tmp_path: Path, monkeypatch
) -> None:
    """1b-2 zero-behavior-change pin: an append WITHOUT the new flags produces an event
    byte-shape-identical to pre-1b-2 — cli-manual/cli-manual and NO delete_reason key
    (record() only sets the key when a reason is passed)."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")

    rc = ledger.main(
        [
            "append",
            "--project", "demo",
            "--task", "t1",
            "--kind", "queue.uri",
            "--op", "update",
            "--relpath", "demo/queue/t1.uri",
        ]
    )
    assert rc == 0
    events = ledger.tail(home, "demo", 10)
    assert events[0]["writer"] == "cli-manual"
    assert events[0]["source"] == "cli-manual"
    assert "delete_reason" not in events[0]


def test_cli_probe_reports_failure_exit_code(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    project_dir = home / "demo"
    project_dir.mkdir(parents=True)
    (project_dir / "ledger-state").write_text("occupied", encoding="utf-8")
    rc = ledger.main(["probe", "--project", "demo"])
    assert rc == 1


# ─── 1b: `handoff ledger verify --all` multi-task mode ───────────────────────────


def test_enumerate_tasks_finds_task_with_live_sidecar(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    (home / project / "queue").mkdir(parents=True)
    (home / project / "queue" / "t1.md").write_text("x", encoding="utf-8")
    (home / project / "queue" / "t1.uri").write_text("x", encoding="utf-8")
    assert ledger._enumerate_tasks(home, project) == {"t1"}


def test_enumerate_tasks_excludes_task_whose_sidecars_were_all_gcd(tmp_path: Path) -> None:
    """A task the ledger REMEMBERS (via a past event) but whose sidecars are all gone —
    a legitimately GC'd task — must NOT be enumerated: --all scans on-disk breadcrumbs,
    never replays the ledger to resurrect history (design §6 DoD)."""
    home = tmp_path / "handoff"
    project = "demo"
    ref = _ref(home, project, "gcd-task", "queue.md")
    ledger.record(ref, home / project / "queue" / "gcd-task.md", op=ledger.OP_CREATE, content_hash="x")
    ledger.record(ref, home / project / "queue" / "gcd-task.md", op=ledger.OP_DELETE, content_hash="x")
    # no on-disk sidecar for gcd-task at all
    assert ledger._enumerate_tasks(home, project) == set()


def test_enumerate_tasks_includes_batch_id_and_sub_task_ids_excludes_batch_level_files(
    tmp_path: Path,
) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    batch_dir = home / project / "batches" / "b1"
    batch_dir.mkdir(parents=True)
    (batch_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (batch_dir / "fan-in.env").write_text("x", encoding="utf-8")
    (batch_dir / "_fanin_triggered").touch()
    (batch_dir / "sub-a.done").write_text("x", encoding="utf-8")
    (batch_dir / "sub-a.heartbeat").touch()
    tasks = ledger._enumerate_tasks(home, project)
    assert tasks == {"b1", "sub-a"}  # NOT "fan-in" (from fan-in.env) or "manifest" (from manifest.json)


def test_enumerate_tasks_ignores_atomic_replace_temp_residue(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    queue_dir = home / project / "queue"
    queue_dir.mkdir(parents=True)
    (queue_dir / ".t1.md.tmp.12345.6789").write_text("x", encoding="utf-8")
    assert ledger._enumerate_tasks(home, project) == set()


def test_enumerate_tasks_ignores_external_inbox_delivery(tmp_path: Path) -> None:
    # A cross-project INBOX delivery (e.g. dharmaxis 中枢 writes queue/INBOX-from-*.md
    # directly) is NOT a task sidecar — no .uri, no handoff write path, so the ledger has
    # no event for it. It just happens to land in queue/ and match the {task}.md shape;
    # reverse-parsing it into a task makes verify flag it as an unexplained queue.md
    # `extra` forever → DEGRADED, poisoning the sweep alarm (C0). A real sibling task in
    # the same dir must still be discovered.
    home = tmp_path / "handoff"
    project = "demo"
    queue_dir = home / project / "queue"
    queue_dir.mkdir(parents=True)
    (queue_dir / "INBOX-from-x-y.md").write_text("cross-project message", encoding="utf-8")
    (queue_dir / "sw-real.md").write_text("real task sidecar", encoding="utf-8")
    assert ledger._enumerate_tasks(home, project) == {"sw-real"}


def test_verify_all_reports_per_task_and_aggregates_summary_by_kind(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    for task in ("t1", "t2"):
        path = home / project / "ack" / f"{task}.queued"
        atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "ack.queued"))

    report = ledger.verify_all(home, project)

    assert report["project"] == project
    assert set(report["tasks"]) == {"t1", "t2"}
    assert report["tasks"]["t1"]["kinds"]["ack.queued"]["state"] == ledger.STATE_OK
    summary = report["summary"]["ack.queued"]
    assert summary["tasks_seen"] == 2
    assert summary["ok"] == 2
    assert summary["degraded"] == 0
    assert summary["any_degraded"] is False


def test_verify_all_summary_flags_any_degraded_across_tasks(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    # t1: clean covered kind -> OK
    atomic.atomic_replace(
        home / project / "ack" / "t1.queued", "v1", ledger=_ref(home, project, "t1", "ack.queued")
    )
    # t2: discoverable via a live queue.md sidecar, but its ack.queued kind is DEGRADED —
    # the ledger claims a content it never actually landed (the file is missing on disk).
    atomic.atomic_replace(
        home / project / "queue" / "t2.md", "v1", ledger=_ref(home, project, "t2", "queue.md")
    )
    ledger.record(
        _ref(home, project, "t2", "ack.queued"),
        home / project / "ack" / "t2.queued",
        op=ledger.OP_CREATE,
        content_hash="deadbeef",
    )
    (home / project / "ack").mkdir(parents=True, exist_ok=True)

    report = ledger.verify_all(home, project)

    assert report["tasks"]["t2"]["kinds"]["ack.queued"]["state"] == ledger.STATE_DEGRADED
    summary = report["summary"]["ack.queued"]
    assert summary["tasks_seen"] == 2
    assert summary["ok"] == 1
    assert summary["degraded"] == 1
    assert summary["any_degraded"] is True


def test_verify_all_not_degraded_by_external_inbox_delivery(tmp_path: Path) -> None:
    # Reverse of test_verify_all_summary_flags_any_degraded_across_tasks: an external
    # cross-project INBOX delivery sitting in queue/ (bytes on disk, zero ledger history,
    # and never any) must NOT drive the project's verify_all summary to any_degraded — it
    # is not a task sidecar and so not in verify scope at all. Before the _enumerate_tasks
    # fix it was reverse-parsed into a task whose queue.md kind reported a permanent
    # `extra` → DEGRADED → any_degraded=True (the C0 sweep-alarm poison).
    home = tmp_path / "handoff"
    project = "demo"
    # one clean, real, fully-ledgered task
    atomic.atomic_replace(
        home / project / "ack" / "sw-real.queued",
        "v1",
        ledger=_ref(home, project, "sw-real", "ack.queued"),
    )
    # the external delivery — no ledger event backs it
    queue_dir = home / project / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / "INBOX-from-x-y.md").write_text("cross-project message", encoding="utf-8")

    report = ledger.verify_all(home, project)

    assert "INBOX-from-x-y" not in report["tasks"]
    assert set(report["tasks"]) == {"sw-real"}
    assert all(not kind["any_degraded"] for kind in report["summary"].values())


def test_write_verify_latest_persists_readable_json(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    atomic.atomic_replace(
        home / project / "ack" / "t1.queued", "v1", ledger=_ref(home, project, "t1", "ack.queued")
    )
    report = ledger.verify_all(home, project)

    path = ledger.write_verify_latest(home, project, report)

    assert path == home / project / "ledger-state" / "verify-latest.json"
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["project"] == project
    assert loaded["tasks"]["t1"]["kinds"]["ack.queued"]["state"] == ledger.STATE_OK
    # no leftover temp residue from the hand-rolled atomic write
    assert not list(path.parent.glob(".*.tmp.*"))


def test_cli_verify_all_writes_verify_latest_and_prints_json(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    project = "demo"
    atomic.atomic_replace(
        home / project / "ack" / "t1.queued", "v1", ledger=_ref(home, project, "t1", "ack.queued")
    )

    rc = ledger.main(["verify", "--project", project, "--all"])

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out["tasks"]) == {"t1"}
    assert (home / project / "ledger-state" / "verify-latest.json").exists()


def test_cli_verify_task_and_all_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit):
        ledger._build_parser().parse_args(
            ["verify", "--project", "demo", "--task", "t1", "--all"]
        )


def test_cli_verify_requires_task_or_all() -> None:
    with pytest.raises(SystemExit):
        ledger._build_parser().parse_args(["verify", "--project", "demo"])


# ─── 1b-2 fix1 P1-B: baseline snapshot (migration-noise real fix) ─────────────────


def _stock_file(home: Path, rel: str, content: str = "stock\n") -> Path:
    """An on-disk sidecar with NO ledger event — the pre-enablement breadcrumb shape."""
    p = home / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def test_baseline_clears_pre_enablement_saturation(tmp_path: Path) -> None:
    """The P1-B integration pin: stock covered-kind files with no events saturate verify
    at extra→DEGRADED forever (no automatic decay — prune.py excludes .spawned/.submitted
    and never touches launched/; handle_cleanup_orphan is dry-run). One `baseline` run
    backfills honest snapshot events and the saturation clears to OK."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/ack/t1.submitted")
    _stock_file(home, f"{project}/launched/t1-42.txt")
    _stock_file(home, f"{project}/queue/t2.md")

    before = ledger.verify_all(home, project)
    assert before["summary"]["ack.submitted"]["any_degraded"] is True
    assert before["summary"]["launched"]["any_degraded"] is True
    assert before["summary"]["queue.md"]["any_degraded"] is True

    result = ledger.baseline(home, project)
    assert result["appended"] == 3

    after = ledger.verify_all(home, project)
    assert after["summary"]["ack.submitted"]["any_degraded"] is False
    assert after["summary"]["launched"]["any_degraded"] is False
    assert after["summary"]["queue.md"]["any_degraded"] is False
    assert after["tasks"]["t1"]["kinds"]["ack.submitted"]["state"] == ledger.STATE_OK
    # honesty contract: the backfilled events are permanently marked as snapshots,
    # never witnessed writes — and verify surfaces the count to reviewers.
    assert after["tasks"]["t1"]["events_by_source"] == {"baseline-snapshot": 2}
    for e in ledger.tail(home, project, 10):
        assert e["source"] == "baseline-snapshot"
        assert e["writer"] == "ledger-baseline"
        assert e["op"] == ledger.OP_CREATE


def test_baseline_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/ack/t1.submitted")
    first = ledger.baseline(home, project)
    assert first["appended"] == 1
    second = ledger.baseline(home, project)
    assert second["appended"] == 0
    # 1b-2 fix2 (P1-α CLI wording): the two skip reasons are counted APART — a re-run
    # skip is existing-history, never mislabeled cross-task-duplicate (or vice versa).
    assert second["skipped_existing"] >= 1
    assert second["skipped_cross_task"] == 0
    # physically clean too: exactly one event line, not a growing duplicate tail
    assert len(ledger.tail(home, project, 100)) == 1


def test_baseline_never_papers_over_a_deleted_but_present_divergence(tmp_path: Path) -> None:
    """A relpath with ANY event history — even a delete tombstone — is skipped: the
    ledger says deleted, the file exists ⇒ that is real post-observation drift and must
    STAY extra→DEGRADED (baselining it away would forge an OK for an uncovered write)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    path = home / project / "ack" / f"{task}.submitted"
    ref = ledger.LedgerWrite(
        home=home, project=project, task=task, kind="ack.submitted",
        writer="auto-continue.sh", source="bash-launcher",
    )
    path.parent.mkdir(parents=True)
    path.write_text("v1", encoding="utf-8")
    ledger.record(ref, path, op=ledger.OP_CREATE, content_hash=ledger.content_hash16(b"v1"))
    ledger.ledger_unlink(path, ledger=ref)          # honest delete tombstone
    path.write_text("resurrected", encoding="utf-8")  # out-of-band re-creation

    result = ledger.baseline(home, project)
    assert result["appended"] == 0  # tombstoned relpath is NOT backfilled

    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.submitted"]["state"] == ledger.STATE_DEGRADED
    assert report["kinds"]["ack.submitted"]["extra"] == [f"{project}/ack/{task}.submitted"]


def test_baseline_backfills_unverifiable_kinds_too_without_changing_their_state(tmp_path: Path) -> None:
    """Scope = the full censused scan (covered AND unverifiable): an UNVERIFIABLE kind's
    baseline event is inert for today's verdict but keeps a FUTURE promotion from
    re-saturating. The verdict stays UNVERIFIABLE (AC-1 classification is untouched)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    _stock_file(home, f"{project}/ack/{task}.spawned")
    result = ledger.baseline(home, project)
    assert result["appended"] == 1
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.spawned"]["state"] == ledger.STATE_UNVERIFIABLE
    assert ledger.tail(home, project, 10)[0]["kind"] == "ack.spawned"


def test_cli_baseline_gated_by_shadow_projects(tmp_path: Path, monkeypatch, capsys) -> None:
    """Same gate as `append`: not opted in ⇒ refuse (exit 1, zero events); opted in ⇒
    backfill runs and reports its counts."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    _stock_file(home, "demo/ack/t1.submitted")

    (home / "config.json").write_text('{"ledger_shadow_projects": []}', encoding="utf-8")
    assert ledger.main(["baseline", "--project", "demo"]) == 1
    assert "refused" in capsys.readouterr().err
    assert ledger.tail(home, "demo", 10) == []

    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")
    assert ledger.main(["baseline", "--project", "demo"]) == 0
    out = capsys.readouterr().out
    assert "appended=1" in out
    assert len(ledger.tail(home, "demo", 10)) == 1


def test_cli_append_cannot_claim_baseline_snapshot_source(tmp_path: Path, monkeypatch) -> None:
    """Anti-forgery: `ledger append --source baseline-snapshot` must be rejected at the
    parser layer — a baseline claim can only be minted by the baseline subcommand."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        ledger.main(
            [
                "append", "--project", "demo", "--task", "t1", "--kind", "ack.queued",
                "--op", "create", "--relpath", "demo/ack/t1.queued",
                "--source", "baseline-snapshot",
            ]
        )
    assert exc.value.code == 2
    assert ledger.tail(home, "demo", 10) == []


# ─── 1b-2 fix1 P2-4: events_by_source (full minting-surface visibility) ───────────


def test_events_by_source_counts_raw_lines_including_superseded(
    tmp_path: Path, monkeypatch
) -> None:
    """manual_events folds to last-event-per-relpath, so a forged manual event vanishes
    from it the moment a facade write supersedes it — events_by_source counts RAW lines
    and keeps the full minting surface visible to a reviewer."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")
    project, task = "demo", "t1"
    path = home / project / "ack" / f"{task}.queued"
    ref = _ref(home, project, task, "ack.queued")

    ledger.record(ref, path, op=ledger.OP_CREATE, content_hash="aaa")
    rc = ledger.main(
        [
            "append", "--project", project, "--task", task, "--kind", "ack.queued",
            "--op", "update", "--relpath", f"{project}/ack/{task}.queued",
            "--content-hash", "f0f0f0f0",
        ]
    )
    assert rc == 0
    ledger.record(ref, path, op=ledger.OP_UPDATE, content_hash="bbb")  # supersedes the forge

    report = ledger.verify(home, project, task)
    assert report["manual_events"] == 0  # folded away — insufficient alone (the P2-4 point)
    assert report["events_by_source"] == {"python": 2, "cli-manual": 1}


# ─── 1b-2 fix2 P1-α: launched ownership = exact reverse-parse (never prefix glob) ──


def test_scan_actual_launched_exact_reverse_parse_fix_chain(tmp_path: Path) -> None:
    """Fix-chain task naming (`sw-a` / `sw-a-fix1`) must never let the short-prefix task
    steal the long-named task's launched files — the old `{task}-*.txt` glob did exactly
    that (live collision: sw-coord-p40 claimed sw-coord-p40-e2e's file)."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/launched/sw-a-1781856333292868000.txt")
    _stock_file(home, f"{project}/launched/sw-a-fix1-1781888809976483000.txt")

    a = ledger._scan_actual(home, project, "sw-a")
    fix1 = ledger._scan_actual(home, project, "sw-a-fix1")
    assert set(a) == {f"{project}/launched/sw-a-1781856333292868000.txt"}
    assert set(fix1) == {f"{project}/launched/sw-a-fix1-1781888809976483000.txt"}


def test_scan_actual_launched_ignores_non_conforming_names(tmp_path: Path) -> None:
    """A launched entry that doesn't reverse-parse as `<task>-<digits>.txt` belongs to no
    task (unclaimable) — under the old glob, `sw-a-notes.txt` was claimable by `sw-a`."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/launched/sw-a-notes.txt")  # non-digit suffix
    assert ledger._scan_actual(home, project, "sw-a") == {}
    assert "sw-a" not in ledger._enumerate_tasks(home, project)


def test_enumerate_tasks_includes_launched_only_task_via_exact_parse(tmp_path: Path) -> None:
    """An orphan launched file (its task has no queue/ack/batch breadcrumb) gets its own
    task entry — verify --all covers it and baseline can backfill it, instead of the
    file dangling claimable-by-prefix."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/launched/orphan-task-42.txt")
    assert ledger._enumerate_tasks(home, project) == {"orphan-task"}


def test_baseline_fix_chain_attribution_and_verify_no_cross_claim(tmp_path: Path) -> None:
    """The P1-α integration pin: with `sw-a` and `sw-a-fix1` coexisting, baseline mints
    each launched file under its TRUE owner (the old first-claimer-wins glob minted a
    permanent `task=sw-a` forgery for fix1's file — append-only, uncorrectable, leaving
    the true owner extra→DEGRADED forever), and verify never crosses the boundary."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/launched/sw-a-100.txt", "a\n")
    _stock_file(home, f"{project}/launched/sw-a-fix1-200.txt", "b\n")

    result = ledger.baseline(home, project)
    assert result["appended"] == 2
    assert result["skipped_cross_task"] == 0  # old code: fix1's file yielded here

    owner_by_relpath = {
        e["sidecar_relpath"]: e["task"] for e in ledger.tail(home, project, 10)
    }
    assert owner_by_relpath == {
        f"{project}/launched/sw-a-100.txt": "sw-a",
        f"{project}/launched/sw-a-fix1-200.txt": "sw-a-fix1",
    }

    for task in ("sw-a", "sw-a-fix1"):
        report = ledger.verify(home, project, task)
        assert report["kinds"]["launched"]["state"] == ledger.STATE_OK, (task, report)
        assert report["kinds"]["launched"]["extra"] == []
        assert report["kinds"]["launched"]["missing"] == []


def test_verify_does_not_count_other_tasks_launched_file(tmp_path: Path) -> None:
    """verify(sw-a) with ONLY fix1's file on disk: the file belongs to sw-a-fix1, so it
    must appear NOWHERE in sw-a's report (the old glob counted it as sw-a's extra —
    here the launched kind rightly drops out of the report entirely, since sw-a has no
    launched relpath at all)."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/launched/sw-a-fix1-200.txt")
    report = ledger.verify(home, project, "sw-a")
    stolen = f"{project}/launched/sw-a-fix1-200.txt"
    for kind_report in report["kinds"].values():
        assert stolen not in kind_report["extra"]
        assert stolen not in kind_report["missing"]
        assert stolen not in kind_report["content_mismatch"]
    assert "launched" not in report["kinds"]  # no relpath ⇒ kind absent, not falsely OK


# ─── 1b-2 fix2 P2-1: baseline probe fail-closed + confirmed-landed count ──────────


def test_cli_baseline_refuses_on_probe_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    """Fresh enablement with an unusable ledger-state/ (here: a FILE squatting the dir
    path) must refuse BEFORE minting — the old flow minted, lost the append AND the
    spool record (`_spool_record` never first-mkdirs), then printed appended=N."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")
    _stock_file(home, "demo/ack/t1.submitted")
    state_dir = home / "demo" / "ledger-state"
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    state_dir.write_text("squatter", encoding="utf-8")  # mkdir(exist_ok=True) → OSError

    assert ledger.main(["baseline", "--project", "demo"]) == 1
    err = capsys.readouterr().err
    assert "readiness probe failed" in err
    assert ledger.tail(home, "demo", 10) == []  # nothing minted


def test_cli_baseline_reports_unconfirmed_when_appends_silently_fail(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """`appended` is confirmed-landed, never invocation-count: with the ledger dir path
    squatted by a FILE every append fails into the spool — the CLI must print
    appended=0, surface the shortfall loudly, and exit nonzero (the old code printed
    appended=N with zero events on disk)."""
    home = tmp_path / "handoff"
    home.mkdir(parents=True)
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text('{"ledger_shadow_projects": ["demo"]}', encoding="utf-8")
    _stock_file(home, "demo/ack/t1.submitted")
    (home / "demo" / "ledger").write_text("squatter", encoding="utf-8")

    rc = ledger.main(["baseline", "--project", "demo"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "appended=0" in captured.out
    assert "did NOT land" in captured.err
    # the failure is auditable: the probe pre-created ledger-state/, so the spool
    # captured every failed append instead of dropping them on the floor
    spool = home / "demo" / "ledger-state" / "spool.jsonl"
    assert spool.exists() and spool.read_text(encoding="utf-8").strip()


# ─── 1b-2 fix2 P2-2: baseline seals a torn tail before minting ────────────────────


def test_baseline_seals_torn_tail_no_glue_no_double_mint(tmp_path: Path) -> None:
    """A torn tail (crash mid-append) must be sealed with a newline BEFORE the first
    baseline event is appended — otherwise that event glues onto the partial line (one
    corrupt line swallowing both) and a re-run physically double-mints it."""
    home = tmp_path / "handoff"
    project = "demo"
    _stock_file(home, f"{project}/ack/t1.submitted")
    ledger_file = ledger.ledger_path(home, project)
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    ledger_file.write_bytes(b'{"partial-torn-tail-no-newline')  # unparseable, no \n

    result = ledger.baseline(home, project)
    assert result["torn_tail_sealed"] is True
    assert result["appended"] == 1  # confirmed-landed despite the torn tail
    assert result["corrupt_lines"] == 1  # pre-existing damage surfaced, not hidden

    # the minted event parses (it did NOT glue onto the torn line)
    state, torn, corrupt = ledger.replay(home, project)
    assert state[f"{project}/ack/t1.submitted"]["op"] == ledger.OP_CREATE
    assert torn is False  # sealed — the corrupt line is closed, no longer a torn tail
    assert corrupt == 1

    # physical-line idempotence: a re-run mints nothing new
    again = ledger.baseline(home, project)
    assert again["appended"] == 0
    assert again["torn_tail_sealed"] is False
    raw_lines = [ln for ln in ledger_file.read_bytes().split(b"\n") if ln.strip()]
    assert len(raw_lines) == 2  # sealed corrupt line + exactly ONE minted event
