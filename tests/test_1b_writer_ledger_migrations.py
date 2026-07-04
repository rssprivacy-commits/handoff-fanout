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
from handoff_fanout import dump, ledger, retro_gate, watchdog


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
