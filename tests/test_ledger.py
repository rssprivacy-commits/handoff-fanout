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
    state, torn = ledger.replay(home, "demo")
    assert torn is False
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


# ─── covered-kind parity via the real atomic.py chokepoints ──────────────────────


def test_covered_kind_parity_create_update_delete(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    path = home / project / "queue" / f"{task}.uri"

    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "queue.uri"))
    atomic.atomic_replace(path, "v2", ledger=_ref(home, project, task, "queue.uri"))
    report = ledger.verify(home, project, task)
    assert report["kinds"]["queue.uri"]["state"] == ledger.STATE_OK
    assert report["kinds"]["queue.uri"]["extra"] == []
    assert report["kinds"]["queue.uri"]["missing"] == []

    ledger.ledger_unlink(path, ledger=_ref(home, project, task, "queue.uri"))
    report2 = ledger.verify(home, project, task)
    assert report2["kinds"]["queue.uri"]["state"] == ledger.STATE_OK  # both sides agree: gone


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
    path = home / project / "queue" / f"{task}.uri"
    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "queue.uri"))
    path.write_text("tampered-not-via-facade", encoding="utf-8")  # bypasses the ledger
    report = ledger.verify(home, project, task)
    assert report["kinds"]["queue.uri"]["state"] == ledger.STATE_DEGRADED
    assert report["kinds"]["queue.uri"]["content_mismatch"] == [f"{project}/queue/{task}.uri"]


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


def test_launcher_owned_kinds_are_unverifiable(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    for kind in ("ack.spawned", "ack.submitted"):
        assert ledger.UNVERIFIABLE_KINDS[kind]
    report = ledger.verify(home, project, task)
    assert report["kinds"]["ack.spawned"]["state"] == ledger.STATE_UNVERIFIABLE
    assert report["kinds"]["ack.submitted"]["state"] == ledger.STATE_UNVERIFIABLE


def test_uncensused_kind_defaults_unverifiable(tmp_path: Path) -> None:
    """A kind neither in COVERED_KINDS nor UNVERIFIABLE_KINDS (a future writer nobody
    census'd yet) must fail SAFE to UNVERIFIABLE, never silently OK."""
    home = tmp_path / "handoff"
    ref = _ref(home, "demo", "t1", "totally.unknown.kind")
    ledger.record(ref, home / "demo" / "queue" / "t1.unknown", op=ledger.OP_CREATE, content_hash="x")
    report = ledger.verify(home, "demo", "t1")
    assert report["kinds"]["totally.unknown.kind"]["state"] == ledger.STATE_UNVERIFIABLE


# ─── fault injection: ledger/ read-only ──────────────────────────────────────────


def test_readonly_ledger_dir_falls_back_to_spool_without_blocking_write(tmp_path: Path) -> None:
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
        path = home / project / "queue" / f"{task}.uri"
        # The PRIMARY write must succeed regardless of the ledger being unwritable
        # (fail-open is absolute — this is the whole point of a shadow observer).
        atomic.atomic_replace(path, "v1", ledger=_ref(home, project, task, "queue.uri"))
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
        assert report["kinds"]["queue.uri"]["state"] == ledger.STATE_DEGRADED
    finally:
        os.chmod(ledger_dir, stat.S_IRWXU)  # restore so tmp_path cleanup can rmtree it


# ─── readiness probe / fail-closed ────────────────────────────────────────────────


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
    out = capsys.readouterr().out + capsys.readouterr().err
    # cached call above already printed once; a second call must NOT re-print (memoized).
    assert ledger.is_spool_ready_cached(home, project) is False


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
    path = home / project / "queue" / "fresh-task.uri"
    atomic.atomic_replace(path, "v1", ledger=_ref(home, project, "fresh-task", "queue.uri"))
    report = ledger.verify(home, project, "fresh-task")
    assert report["spool_overflow"] is True
    assert report["kinds"]["queue.uri"]["state"] == ledger.STATE_DEGRADED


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

    state, torn = ledger.replay(home, project)
    assert torn is True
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
    state, torn = ledger.replay(home, project)
    assert torn is False  # only a TAIL parse failure sets this
    assert state["demo/queue/t1.uri"]["content_hash"] == "bbb"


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

    state, torn = ledger.replay(home, project)
    assert torn is False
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


# ─── temp-path normalization (census §2) ─────────────────────────────────────────


def test_atomic_replace_temp_file_never_counted_as_extra(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    project, task = "demo", "t1"
    qdir = home / project / "queue"
    qdir.mkdir(parents=True)
    # Simulate a leftover temp file from a crashed atomic_replace (never cleaned up).
    (qdir / f".{task}.uri.tmp.12345.6789").write_text("partial", encoding="utf-8")
    report = ledger.verify(home, project, task)
    assert report["kinds"]["queue.uri"]["extra"] == []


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


def test_cli_append_is_explicit_operator_action_bypassing_shadow_gate(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    # No config.json at all (feature globally off) — `append` still writes, because it
    # is a deliberate manual CLI action, not the automatic facade double-write.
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


def test_cli_probe_reports_failure_exit_code(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    project_dir = home / "demo"
    project_dir.mkdir(parents=True)
    (project_dir / "ledger-state").write_text("occupied", encoding="utf-8")
    rc = ledger.main(["probe", "--project", "demo"])
    assert rc == 1
