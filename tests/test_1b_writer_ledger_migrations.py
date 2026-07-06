"""HF-v2 Phase 1b-1 — real-call ledger coverage for the previously python-uncovered
writers docs/ledger-writer-census.md §1.1/§1.1a/§1.1b named: watchdog.py's mode 2/3/5
call sites and retro_gate.py's ``_write_blocked_md``.

Each test drives the ACTUAL production entry point (``scan_batch`` / ``scan_orphan_spawns``
/ ``_write_blocked_md``) rather than calling the ``ledger`` facade functions directly —
proving the real call site now threads ``cfg``/``ledger=`` through, not just that the
facade itself works (test_ledger.py already covers the facade in isolation).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from handoff_fanout import config as _config
from handoff_fanout import dump, gc_singlepane, ledger, reclaim, retro_gate, watchdog


def _init_git(ws: Path) -> None:
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=ws, check=True)
    (ws / "a.py").write_text("a\n")
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)


def _cfg(home: Path, project: str) -> _config.Config:
    return _config.Config(home=home, ledger_shadow_projects=[project])


# ─── watchdog.py mode-1 precheck: batch.corrupted (watchdog.py:143 -> dump.load_manifest) ──


def test_scan_batch_corrupt_manifest_records_batch_corrupted(tmp_path: Path) -> None:
    """1b: ``scan_batch`` now passes ``cfg=cfg`` into ``dump.load_manifest`` — a corrupt
    manifest's ``_corrupted`` sentinel create is no longer silently unledgered."""
    home = tmp_path / "handoff"
    project, batch_id = "demo", "b1"
    cfg = _cfg(home, project)
    batch_dir = home / project / "batches" / batch_id
    batch_dir.mkdir(parents=True)
    (batch_dir / "manifest.json").write_text("{not valid json", encoding="utf-8")

    watchdog.scan_batch(batch_dir, cfg)

    assert (batch_dir / "_corrupted").exists()
    events = ledger.tail(home, project, 20)
    corrupted = [e for e in events if e["kind"] == "batch.corrupted"]
    assert corrupted, "expected a ledger event for the corrupted-manifest sentinel"
    assert corrupted[-1]["op"] == ledger.OP_CREATE
    assert corrupted[-1]["task"] == batch_id


# ─── watchdog.py mode 2: batch.fanin_triggered delete (watchdog.py's stale-heartbeat reset) ──


def _base_manifest(batch_id: str, **overrides) -> dict:
    manifest = {
        "schema_version": dump.SCHEMA_VERSION,
        "batch_id": batch_id,
        "fan_in_task": "fanin",
        "sub_tasks": [{"id": "sub-a", "brief": "x", "file_ownership": [], "depends_on": []}],
    }
    manifest.update(overrides)
    return manifest


def test_scan_batch_mode2_stale_fanin_heartbeat_records_fanin_triggered_delete(
    tmp_path: Path,
) -> None:
    """1b: watchdog.py's mode-2 stale-heartbeat reset loop now routes BOTH markers through
    ``ledger.ledger_unlink()`` — only ``_fanin_triggered`` (a censused kind) is ledgered;
    ``_fan_in_started`` (liveness-state, not a kind) must stay a silent no-op ledger=None."""
    home = tmp_path / "handoff"
    project, batch_id = "demo", "b1"
    cfg = _cfg(home, project)
    batch_dir = home / project / "batches" / batch_id
    batch_dir.mkdir(parents=True)
    (batch_dir / "manifest.json").write_text(json.dumps(_base_manifest(batch_id)), encoding="utf-8")
    (batch_dir / "_fanin_triggered").touch()
    started = batch_dir / "_fan_in_started"
    started.touch()
    old = time.time() - 1000
    os.utime(started, (old, old))

    watchdog.scan_batch(batch_dir, cfg)

    assert not (batch_dir / "_fanin_triggered").exists()
    assert not started.exists()
    events = ledger.tail(home, project, 20)
    fanin_events = [e for e in events if e["kind"] == "batch.fanin_triggered"]
    assert fanin_events, "expected a delete event for the stale _fanin_triggered marker"
    assert fanin_events[-1]["op"] == ledger.OP_DELETE
    assert fanin_events[-1]["task"] == batch_id
    # _fan_in_started is liveness-state, never a censused kind — must produce NO event
    assert not any("_fan_in_started" in (e.get("sidecar_relpath") or "") for e in events)


# ─── watchdog.py mode 3: batch.fanin_triggered create + batch.fanin_env + queue.md/.uri ──


def test_scan_batch_mode3_timeout_records_all_four_degraded_fan_in_writes(
    tmp_path: Path, monkeypatch
) -> None:
    """1b: the full timeout-degradation path (mode 3) — ``scan_batch``'s own
    ``atomic_create(_fanin_triggered, ledger=...)`` PLUS ``_dump_degraded_fan_in``'s three
    writes (``batch.fanin_env`` / ``queue.md`` / ``queue.uri``) — all now thread `ledger=`."""
    home = tmp_path / "handoff"
    project, batch_id = "demo", "b1"
    # _dump_degraded_fan_in re-derives its own batch_dir from handoff_root() (env-based)
    # rather than cfg.home — HANDOFF_HOME must agree with `home` for the real write to
    # land where this test looks for it.
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    ws = home.parent / "ws"
    ws.mkdir()
    _init_git(ws)
    cfg = _cfg(home, project)
    batch_dir = home / project / "batches" / batch_id
    batch_dir.mkdir(parents=True)
    created_at = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    manifest = _base_manifest(
        batch_id, workspace=str(ws), created_at=created_at, timeout_hours=3, fan_in_task="fanin"
    )
    (batch_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    watchdog.scan_batch(batch_dir, cfg)

    queue_dir = cfg.queue_dir(project)
    assert (queue_dir / "fanin-watchdog.md").exists()
    assert (queue_dir / "fanin-watchdog.uri").exists()
    assert (batch_dir / "fan-in.env").exists()
    assert (batch_dir / "_fanin_triggered").exists()

    events = ledger.tail(home, project, 50)
    kinds_ops = {(e["kind"], e["op"]) for e in events}
    assert ("batch.fanin_triggered", ledger.OP_CREATE) in kinds_ops
    assert ("batch.fanin_env", ledger.OP_UPDATE) in kinds_ops
    assert ("queue.md", ledger.OP_UPDATE) in kinds_ops
    assert ("queue.uri", ledger.OP_UPDATE) in kinds_ops
    md_event = next(e for e in events if e["kind"] == "queue.md")
    assert md_event["task"] == "fanin-watchdog"
    assert md_event["writer"] == "watchdog.py"


# ─── watchdog.py mode 5: queue.BLOCKED.md (orphan spawn detector) ────────────────────


def test_scan_orphan_spawns_records_queue_blocked_md(tmp_path: Path, monkeypatch) -> None:
    """1b: ``_mark_orphan``'s ``write_with_fsync`` now threads ``ledger=`` through."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    ack_dir = home / project / "ack"
    ack_dir.mkdir(parents=True)
    spawned = ack_dir / f"{task}.spawned"
    spawned.touch()
    old = time.time() - (watchdog.ORPHAN_GRACE_SECONDS + 100)
    os.utime(spawned, (old, old))
    (home / "config.json").write_text(json.dumps({"ledger_shadow_projects": [project]}))
    monkeypatch.setenv("HANDOFF_HOME", str(home))

    orphans = watchdog.scan_orphan_spawns()

    assert orphans == 1
    blocked_md = home / project / "queue" / f"{task}.BLOCKED.md"
    assert blocked_md.exists()
    events = ledger.tail(home, project, 20)
    blocked_events = [e for e in events if e["kind"] == "queue.BLOCKED.md"]
    assert blocked_events, "expected a ledger event for the orphan BLOCKED.md"
    assert blocked_events[-1]["op"] == ledger.OP_UPDATE
    assert blocked_events[-1]["task"] == task
    assert blocked_events[-1]["writer"] == "watchdog.py"


# ─── retro_gate.py: queue.BLOCKED.md append (the third independent uncovered writer) ──


def test_write_blocked_md_records_ledger_append_events(tmp_path: Path, monkeypatch) -> None:
    """1b: ``_write_blocked_md``'s bare ``open(target, "a")`` now routes through
    ``ledger.ledger_append_text()``. Idempotent multi-block behavior (a SECOND block on
    the same task appends again) must produce a SECOND, distinct-hash ledger event —
    proving the facade hashes the FULL post-append file, not a per-call delta."""
    home = tmp_path / "handoff"
    home.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    (home / "config.json").write_text(json.dumps({"ledger_shadow_projects": ["demo"]}))

    target = retro_gate._write_blocked_md(
        project="demo",
        task="t1",
        subcode="head-drift",
        attempt_n=1,
        evidence_path=None,
        evidence_hash=None,
        head="deadbeef",
        session_id="sess-1",
        reason="first block",
    )
    assert target.exists()
    events = ledger.tail(home, "demo", 20)
    blocked = [e for e in events if e["kind"] == "queue.BLOCKED.md"]
    assert len(blocked) == 1
    assert blocked[0]["op"] == ledger.OP_UPDATE
    assert blocked[0]["task"] == "t1"
    assert blocked[0]["writer"] == "retro_gate.py"

    retro_gate._write_blocked_md(
        project="demo",
        task="t1",
        subcode="head-drift",
        attempt_n=2,
        evidence_path=None,
        evidence_hash=None,
        head="cafebabe",
        session_id="sess-1",
        reason="second block",
    )
    events2 = ledger.tail(home, "demo", 20)
    blocked2 = [e for e in events2 if e["kind"] == "queue.BLOCKED.md"]
    assert len(blocked2) == 2
    assert blocked2[0]["content_hash"] != blocked2[1]["content_hash"]


# ─── 1b-fix1 (P1-1): a config.json problem UNRELATED to the ledger must NOT crash the ────
#     ledger-observed writers. The 1b migration swapped ``_config.home_dir()`` (bare env +
#     expanduser, never raises) for ``_config.load()`` (raises ``KeyError`` on a structurally-
#     incomplete ``baseline_hooks`` entry) in gc_singlepane.main + retro_gate._write_blocked_md,
#     just to obtain a ``cfg`` for the ledger gate. That violated the design core invariant «the
#     shadow observer never affects/blocks the main flow». The fix loads config DEFENSIVELY
#     (try/except → cfg=None → ledger silent-OFF) while the main path keeps home_dir().


def _write_malformed_ledger_config(home: Path, project: str) -> None:
    """Write a config.json whose ``baseline_hooks`` has a structurally-incomplete entry
    (missing the ``command`` key) — valid JSON, but ``config.load`` raises ``KeyError:
    'command'`` parsing it. It is UNRELATED to the ledger yet co-resident with
    ``ledger_shadow_projects`` (so a NON-defensive load both crashes AND, had it parsed,
    would have enabled the ledger — letting the test assert the degraded state is silent-OFF)."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(
        json.dumps(
            {
                "ledger_shadow_projects": [project],
                "baseline_hooks": [{"name": "broken-hook-missing-command"}],
            }
        ),
        encoding="utf-8",
    )


def _make_supervisor_sidecar(home: Path, project: str, task: str, age_days: float = 5.0) -> Path:
    """A stale, not-live ``supervisor_succession`` singlepane sidecar (+ its workspace) — a
    gc-singlepane quarantine candidate (mirrors test_gc_singlepane._make_sidecar)."""
    spdir = home / project / "singlepane"
    spdir.mkdir(parents=True, exist_ok=True)
    ws_path = spdir / f"{task}.handoff.code-workspace"
    ws_path.write_text("{}")
    queue = home / project / "queue"
    queue.mkdir(parents=True, exist_ok=True)
    sp = queue / f"{task}.singlepane"
    sp.write_text(json.dumps({"workspace": str(ws_path), "role": "supervisor_succession"}))
    old = time.time() - age_days * 86400.0
    os.utime(sp, (old, old))
    return sp


def test_write_blocked_md_survives_ledger_unrelated_config_error(tmp_path, monkeypatch) -> None:
    """P1-1: ``_write_blocked_md`` is the retro gate's graceful-give-up breadcrumb (writes
    BLOCKED.md so owner/AI see WHY it was blocked). A config.json with a malformed
    ``baseline_hooks`` entry (``KeyError`` in ``config.load``, unrelated to the ledger) must
    NOT crash it — the breadcrumb is still written, the ledger degrades to silent-OFF."""
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    _write_malformed_ledger_config(home, "demo")

    # Pre-fix this raised ``KeyError: 'command'`` from the non-defensive ``_config.load()``.
    target = retro_gate._write_blocked_md(
        project="demo",
        task="t1",
        subcode="head-drift",
        attempt_n=1,
        evidence_path=None,
        evidence_hash=None,
        head="deadbeef",
        session_id="sess-1",
        reason="a ledger-unrelated config field is broken",
    )
    assert target.exists(), "the BLOCKED.md breadcrumb must still be written"
    assert "BLOCKED — t1" in target.read_text(encoding="utf-8")
    # Silent-OFF: the load failed → _lref None → no event, despite ``demo`` being nominally
    # in ``ledger_shadow_projects`` (proving the degradation is "ledger off", not "crash").
    assert not [e for e in ledger.tail(home, "demo", 20) if e["kind"] == "queue.BLOCKED.md"]


def test_gc_singlepane_main_survives_ledger_unrelated_config_error(tmp_path, monkeypatch) -> None:
    """P1-1: gc-singlepane is a SAFETY-CRITICAL tool that must run (default dry-run) even when
    the ledger is off for the project. A config.json with a malformed ``baseline_hooks`` entry
    (``KeyError`` in ``config.load``, unrelated to the ledger) must NOT crash it — dry-run
    completes, and under ``--execute`` the quarantine still lands (exercising the
    ``_lref(cfg=None)`` write branch) with the ledger degraded to silent-OFF."""
    home = tmp_path
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    _write_malformed_ledger_config(home, "proj")
    monkeypatch.setattr(gc_singlepane, "_live_code_window_titles", lambda: [])
    sp = _make_supervisor_sidecar(home, "proj", "coord-12")

    # dry-run: pre-fix crashed at ``cfg = _config.load()`` BEFORE any liveness/candidate work.
    assert gc_singlepane.main(["--project", "proj"]) == 0
    assert sp.exists(), "dry-run moves nothing"

    # --execute: the quarantine write path calls ``_lref(cfg=None)`` for the sidecar kind.
    assert gc_singlepane.main(["--project", "proj", "--execute"]) == 0
    assert not sp.exists(), "quarantine still moves the stale sidecar"
    assert (home / "_gc_quarantine").exists()
    # Silent-OFF: no ledger event despite ``proj`` being nominally in ledger_shadow_projects.
    assert not [e for e in ledger.tail(home, "proj", 20) if e["kind"] == "queue.singlepane"]


# ─── reclaim.py (1b-3): ack.reclaim_ack consume-delete → ledger_unlink tombstone ──


def test_reclaim_terminate_pending_ledgers_ack_consume_delete(tmp_path: Path) -> None:
    """1b-3: reclaim.py is the ONLY delete writer of the node-written (censused)
    ``ack/<task>.reclaim_ack.json`` — ``_terminate_pending_state`` (the shared terminal
    cleanup both consume sites funnel through) now routes it via ``ledger_unlink()``:
    the consume mints a delete tombstone with the honest writer identity, while the
    UNCENSUSED ``reclaim_pending.json`` unlink right next to it stays event-free."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    cfg = _cfg(home, project)
    ack = reclaim.ack_file_path(cfg, project, task)
    ack.parent.mkdir(parents=True)
    ack.write_text('{"result": "done"}\n', encoding="utf-8")
    pf = reclaim.pending_path(cfg, project, task)
    pf.write_text("{}\n", encoding="utf-8")

    reclaim._terminate_pending_state(cfg, project, task, "req-1", "run-1", pf)

    assert not ack.exists()
    assert not pf.exists()
    events = ledger.tail(home, project, 20)
    assert [e["kind"] for e in events] == ["ack.reclaim_ack"]  # pending stays unledgered
    tombstone = events[0]
    assert tombstone["op"] == ledger.OP_DELETE
    assert tombstone["task"] == task
    assert tombstone["writer"] == "reclaim.py"
    assert tombstone["source"] == "python"
    assert tombstone["sidecar_relpath"] == f"{project}/ack/{task}.reclaim_ack.json"


def test_reclaim_terminate_pending_ledger_off_stays_silent(tmp_path: Path) -> None:
    """Gate parity: a project NOT in ledger_shadow_projects keeps the exact pre-1b-3
    behavior — files removed, zero events (``_lref`` → None → bare unlink)."""
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    cfg = _config.Config(home=home)  # ledger_shadow_projects=[] (fail-closed default)
    ack = reclaim.ack_file_path(cfg, project, task)
    ack.parent.mkdir(parents=True)
    ack.write_text('{"result": "done"}\n', encoding="utf-8")
    pf = reclaim.pending_path(cfg, project, task)
    pf.write_text("{}\n", encoding="utf-8")

    reclaim._terminate_pending_state(cfg, project, task, "req-1", "run-1", pf)

    assert not ack.exists()
    assert not pf.exists()
    assert ledger.tail(home, project, 20) == []
