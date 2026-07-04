"""Per-project model actuator (spawn-model-actuator-spec) — inject/clear the Claude Code
``model`` setting in ``<workspace>/.claude/settings.local.json`` so a spawned worker runs
on the dispatcher-chosen difficulty tier, and undo it at task closeout WITHOUT clobbering
an owner-set model.

Coverage:
  * pure module: id validation; inject (fresh / merge-preserve / over an owner model);
    clear (remove what we added / RESTORE an owner's prior value / no-op without a marker /
    leave-alone when the owner changed it since inject / idempotent second call);
  * spawn integration: ``handoff spawn --model`` writes settings+marker; no ``--model``
    leaves the file byte-untouched; an invalid ``--model`` fail-closes; a rollback on a
    failed publish clears the injection;
  * closeout integration: ``handoff dump --status done/blocked`` clears; ``--status active``
    (an auto-continue leg) does NOT clear (tier survives continuations); ``handoff
    audit-discharge`` clears (the PRIMARY worker-close path).

Sandbox red line: every test runs against a tmp ``HANDOFF_HOME`` + tmp workspace; no real
queue/config/window is touched.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from handoff_fanout import codex_audit
from handoff_fanout import config as _config
from handoff_fanout import dump
from handoff_fanout import model_actuator as ma
from handoff_fanout import spawn

PROJECT = "wilde-hexe"
OPUS = "claude-opus-4-8[1m]"
FABLE = "claude-fable-5"
HAIKU = "claude-haiku-4-5"


# ─── fixtures / helpers ────────────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "handoff"
    h.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(h))
    return h


def _cfg() -> _config.Config:
    return _config.load()


def _workspace(tmp_path: Path, *, name: str = "repo") -> Path:
    ws = tmp_path / name
    ws.mkdir()
    (ws / "README.md").write_text("hi\n")
    return ws


def _git_workspace(tmp_path: Path, *, name: str = "gitrepo") -> Path:
    ws = tmp_path / name
    ws.mkdir()
    for cmd in (
        ["git", "init", "--quiet", "--initial-branch=main"],
        ["git", "config", "user.email", "t@t.test"],
        ["git", "config", "user.name", "t"],
        ["git", "config", "commit.gpgsign", "false"],
    ):
        subprocess.run(cmd, cwd=ws, check=True)
    (ws / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=ws, check=True)
    return ws


def _settings(ws: Path) -> Path:
    return ws / ".claude" / "settings.local.json"


def _read_settings(ws: Path) -> dict:
    return json.loads(_settings(ws).read_text())


def _write_settings(ws: Path, data: dict) -> None:
    (ws / ".claude").mkdir(parents=True, exist_ok=True)
    _settings(ws).write_text(json.dumps(data))


def _marker(home: Path, project: str = PROJECT) -> Path:
    return home / project / "model-actuator.json"


# ─── id validation ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("m", [OPUS, FABLE, HAIKU, "claude-sonnet-5[1m]", "opus", "claude-sonnet-5"])
def test_valid_model_ids(m: str) -> None:
    assert ma.is_valid_model(m)


@pytest.mark.parametrize("m", ["", " ", "a b", "x" * 65, "bad;rm -rf", "modèl", "-leading"])
def test_invalid_model_ids(m: str) -> None:
    assert not ma.is_valid_model(m)


# ─── inject ────────────────────────────────────────────────────────────────────


def test_inject_fresh_creates_settings_and_marker(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    changed = ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert changed is True
    assert _read_settings(ws) == {"model": OPUS}
    marker = json.loads(_marker(home).read_text())
    assert marker["injected"] == OPUS
    assert marker["prev_present"] is False
    assert marker["prev_model"] is None
    assert marker["settings_path"] == str(_settings(ws))


def test_inject_merge_preserves_other_keys(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    _write_settings(ws, {"permissions": {"allow": ["x"]}, "enableAllProjectMcpServers": True})
    ma.inject_model(_cfg(), PROJECT, ws, FABLE)
    data = _read_settings(ws)
    assert data["model"] == FABLE
    assert data["permissions"] == {"allow": ["x"]}  # preserved
    assert data["enableAllProjectMcpServers"] is True  # preserved


def test_inject_over_owner_model_records_prior(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS, "permissions": {}})  # owner's baseline (erp-like)
    ma.inject_model(_cfg(), PROJECT, ws, HAIKU)
    assert _read_settings(ws)["model"] == HAIKU
    marker = json.loads(_marker(home).read_text())
    assert marker["prev_present"] is True
    assert marker["prev_model"] == OPUS


def test_inject_same_value_is_noop_change_but_records_marker(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS})
    changed = ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert changed is False  # value already OPUS
    marker = json.loads(_marker(home).read_text())
    assert marker["injected"] == OPUS and marker["prev_model"] == OPUS


def test_inject_invalid_raises(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    with pytest.raises(ValueError):
        ma.inject_model(_cfg(), PROJECT, ws, "bad model")


# ─── clear ─────────────────────────────────────────────────────────────────────


def test_clear_removes_key_we_added(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    _write_settings(ws, {"permissions": {"allow": ["x"]}})
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert ma.clear_model(_cfg(), PROJECT) is True
    data = _read_settings(ws)
    assert "model" not in data
    assert data["permissions"] == {"allow": ["x"]}  # other keys survive
    assert not _marker(home).exists()  # marker consumed


def test_clear_removes_file_when_only_key(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)  # no pre-existing settings
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert _read_settings(ws) == {"model": OPUS}
    ma.clear_model(_cfg(), PROJECT)
    assert not _settings(ws).exists()  # don't leave a bare "{}" file


def test_clear_restores_owner_prior_model(home: Path, tmp_path: Path) -> None:
    """The erp-system case: owner had model=opus; a --model haiku dispatch overwrote it;
    closeout must RESTORE opus, never wipe it to global-default."""
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS, "permissions": {"deny": []}})
    ma.inject_model(_cfg(), PROJECT, ws, HAIKU)
    ma.clear_model(_cfg(), PROJECT)
    data = _read_settings(ws)
    assert data["model"] == OPUS  # restored
    assert data["permissions"] == {"deny": []}  # untouched


def test_clear_without_marker_is_noop(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS})  # owner-set, no actuator marker
    assert ma.clear_model(_cfg(), PROJECT) is False
    assert _read_settings(ws) == {"model": OPUS}  # owner's model untouched


def test_clear_leaves_owner_edit_since_inject(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, HAIKU)
    _write_settings(ws, {"model": FABLE})  # owner manually changed it after we injected
    assert ma.clear_model(_cfg(), PROJECT) is False  # current != injected → leave it
    assert _read_settings(ws)["model"] == FABLE
    assert not _marker(home).exists()  # stale marker still consumed


def test_clear_idempotent_second_call(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert ma.clear_model(_cfg(), PROJECT) is True
    assert ma.clear_model(_cfg(), PROJECT) is False  # no marker left


# ─── spawn integration (singlepane; lightweight, no git needed) ─────────────────


def _spawn(ws: Path, task: str, *extra: str) -> int:
    return spawn.main(
        [
            "--project", PROJECT, "--task-id", task, "--role", "worker",
            "--isolation", "singlepane", "--workspace", str(ws),
            "--prompt", "do the thing", *extra,
        ]
    )


def test_spawn_with_model_injects(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    rc = _spawn(ws, "wh-hard", "--model", OPUS)
    assert rc == 0
    assert _read_settings(ws)["model"] == OPUS
    assert _marker(home).exists()


def test_spawn_without_model_leaves_settings_untouched(home: Path, tmp_path: Path) -> None:
    """Default-tier dispatch must NOT touch a project's settings.local.json — protects an
    owner-set model (e.g. erp) from a no-``--model`` worker spawn."""
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS, "permissions": {}})  # owner baseline
    rc = _spawn(ws, "wh-default")
    assert rc == 0
    assert _read_settings(ws) == {"model": OPUS, "permissions": {}}  # byte-untouched
    assert not _marker(home).exists()  # never a marker for a no-model dispatch


def test_spawn_invalid_model_fail_closed(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    rc = _spawn(ws, "wh-bad", "--model", "not a model")
    assert rc == spawn.EXIT_FAIL_CLOSED
    assert not _settings(ws).exists()  # nothing written
    assert not (home / PROJECT / "queue" / "wh-bad.uri").exists()  # no intent published


def test_spawn_rollback_clears_on_publish_failure(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed publish must not leave a stale injected model behind."""
    ws = _workspace(tmp_path)
    # Force the singlepane produce to fail AFTER the model inject (inject runs in run_spawn
    # before dispatch); the rollback branch must clear the model.
    monkeypatch.setattr(
        spawn, "_produce_singlepane", lambda **_: spawn.EXIT_FAIL_CLOSED
    )
    rc = _spawn(ws, "wh-rollback", "--model", FABLE)
    assert rc == spawn.EXIT_FAIL_CLOSED
    assert not _settings(ws).exists()  # injected model rolled back (file removed)
    assert not _marker(home).exists()  # marker consumed by rollback clear


# ─── closeout integration ──────────────────────────────────────────────────────


def _dump(ws: Path, task: str, status: str) -> int:
    return dump.main(
        ["--task", task, "--next", "next", "--project", PROJECT,
         "--workspace", str(ws), "--status", status]
    )


def test_dump_terminal_done_clears(home: Path, tmp_path: Path) -> None:
    ws = _git_workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert _read_settings(ws)["model"] == OPUS
    rc = _dump(ws, "wh-task", "done")
    assert rc == 0
    assert not _settings(ws).exists()  # cleared
    assert not _marker(home).exists()


def test_dump_terminal_blocked_clears(home: Path, tmp_path: Path) -> None:
    ws = _git_workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    rc = _dump(ws, "wh-task", "blocked")
    assert rc == 0
    assert not _settings(ws).exists()


def test_dump_active_does_not_clear(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An auto-continue leg (status=active) keeps the tier so a multi-leg task doesn't
    silently drop from opus back to the global default mid-task. (Dropping the ambient retro
    mandate just lets the active handoff complete; the clear-skip is what's under test.)"""
    monkeypatch.delenv("HANDOFF_RETRO_MANDATE", raising=False)
    ws = _git_workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    rc = _dump(ws, "wh-task", "active")
    assert rc == 0
    assert _read_settings(ws)["model"] == OPUS  # tier preserved
    assert _marker(home).exists()  # marker survives the active leg


def test_dump_terminal_restores_owner_model(home: Path, tmp_path: Path) -> None:
    ws = _git_workspace(tmp_path)
    _write_settings(ws, {"model": OPUS, "permissions": {}})  # owner baseline
    ma.inject_model(_cfg(), PROJECT, ws, HAIKU)
    _dump(ws, "wh-task", "done")
    assert _read_settings(ws)["model"] == OPUS  # restored, not wiped


def test_audit_discharge_clears(home: Path, tmp_path: Path) -> None:
    """The coordinator discharging a worker is the PRIMARY model-actuated worker close."""
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, FABLE)
    rc = codex_audit.main_audit_discharge(
        ["wh-task", "--project", PROJECT, "--verdict", "GREEN",
         "--merge-sha", "abcdef1234567890"]
    )
    assert rc == 0
    assert not _settings(ws).exists()  # cleared at discharge
    assert not _marker(home).exists()


# ─── dual-brain audit regressions (RED findings F1–F7) ──────────────────────────


def test_chained_inject_preserves_owner_baseline(home: Path, tmp_path: Path) -> None:
    """F1 (codex #2 + workflows P1): a SECOND same-project --model inject before the first is
    cleared must NOT bake the first injection in as the 'owner baseline' — the owner's original
    value must survive to be restored. The single-inject tests hid this."""
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS, "permissions": {}})  # owner baseline = opus
    ma.inject_model(_cfg(), PROJECT, ws, FABLE)   # T1: settings=fable, marker.prev=opus
    ma.inject_model(_cfg(), PROJECT, ws, HAIKU)   # T2 before clear: settings=haiku, prev MUST stay opus
    marker = json.loads(_marker(home).read_text())
    assert marker["prev_model"] == OPUS, "second inject clobbered the owner baseline"
    ma.clear_model(_cfg(), PROJECT)               # first closeout restores owner
    assert _read_settings(ws)["model"] == OPUS    # owner's opus survived, not haiku/fable


def test_chained_inject_no_owner_removes_on_clear(home: Path, tmp_path: Path) -> None:
    """Same chaining but the project had NO owner model → after all injections clear, the key is
    gone (never a stale actuator tier baked in as 'owner')."""
    ws = _workspace(tmp_path)  # no pre-existing model
    ma.inject_model(_cfg(), PROJECT, ws, FABLE)
    ma.inject_model(_cfg(), PROJECT, ws, HAIKU)
    marker = json.loads(_marker(home).read_text())
    assert marker["prev_present"] is False
    ma.clear_model(_cfg(), PROJECT)
    assert not _settings(ws).exists()  # removed, not left on an intermediate tier


def test_no_model_spawn_clears_leaked_tier(home: Path, tmp_path: Path) -> None:
    """F2: a worker window auto-closed (reconciler/crash) without a terminal clear leaves an
    injected tier + marker. The NEXT no-model dispatch must clean it so a default-tier worker
    doesn't inherit the leaked tier."""
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)  # simulate a leaked injection (never cleared)
    assert _read_settings(ws)["model"] == OPUS
    rc = _spawn(ws, "wh-default")  # no --model
    assert rc == 0
    assert not _settings(ws).exists()  # leak self-healed at the next dispatch
    assert not _marker(home).exists()


def test_no_model_spawn_leaves_owner_model(home: Path, tmp_path: Path) -> None:
    """F2 safety: clear-on-no-model must be marker-driven — an owner-set model with NO marker
    (the erp-system case) is byte-untouched by a no-model dispatch."""
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS, "permissions": {}})  # owner, no marker
    rc = _spawn(ws, "wh-default")
    assert rc == 0
    assert _read_settings(ws) == {"model": OPUS, "permissions": {}}  # untouched
    assert not _marker(home).exists()


def test_inject_corrupt_settings_raises(home: Path, tmp_path: Path) -> None:
    """F4 (codex #3): a present-but-unparseable settings.local.json is NOT clobbered."""
    ws = _workspace(tmp_path)
    (ws / ".claude").mkdir(parents=True)
    _settings(ws).write_text("{ this is not json ")
    with pytest.raises(ValueError):
        ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert _settings(ws).read_text() == "{ this is not json "  # owner's (broken) file preserved


def test_inject_non_object_settings_raises(home: Path, tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    (ws / ".claude").mkdir(parents=True)
    _settings(ws).write_text('["a list, not an object"]')
    with pytest.raises(ValueError):
        ma.inject_model(_cfg(), PROJECT, ws, OPUS)


def test_spawn_corrupt_settings_fail_closed(home: Path, tmp_path: Path) -> None:
    """F3/F4: --model against a corrupt settings file → fail-closed, no dispatch (禁止静默降级)."""
    ws = _workspace(tmp_path)
    (ws / ".claude").mkdir(parents=True)
    _settings(ws).write_text("}{ broken")
    rc = _spawn(ws, "wh-corrupt", "--model", OPUS)
    assert rc == spawn.EXIT_FAIL_CLOSED
    assert not (home / PROJECT / "queue" / "wh-corrupt.uri").exists()  # no intent published


def test_spawn_inject_oserror_fail_closed(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F3: an OSError during inject → fail-closed (never silently dispatch on the wrong tier)."""
    ws = _workspace(tmp_path)

    def _boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(ma, "inject_model", _boom)
    rc = _spawn(ws, "wh-diskfull", "--model", OPUS)
    assert rc == spawn.EXIT_FAIL_CLOSED
    assert not (home / PROJECT / "queue" / "wh-diskfull.uri").exists()


def test_inject_settings_fail_restores_prior_marker(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #3: a settings write failing mid-RE-inject (over an existing injection) must restore the
    PRIOR marker so the owner baseline it recorded isn't lost."""
    ws = _workspace(tmp_path)
    _write_settings(ws, {"model": OPUS})            # owner baseline = opus
    ma.inject_model(_cfg(), PROJECT, ws, FABLE)     # leak: settings=fable, marker.prev=opus
    assert json.loads(_marker(home).read_text())["prev_model"] == OPUS

    orig = ma._write_json

    def _fail_on_settings(path, data):
        if path.name == "settings.local.json":
            raise OSError("disk full")
        return orig(path, data)

    monkeypatch.setattr(ma, "_write_json", _fail_on_settings)
    with pytest.raises(OSError):
        ma.inject_model(_cfg(), PROJECT, ws, HAIKU)  # re-inject; settings write fails
    restored = json.loads(_marker(home).read_text())
    assert restored["injected"] == FABLE and restored["prev_model"] == OPUS  # PRIOR marker back
    monkeypatch.setattr(ma, "_write_json", orig)
    ma.clear_model(_cfg(), PROJECT)
    assert _read_settings(ws)["model"] == OPUS       # owner opus survived the failed re-inject


def test_inject_fresh_settings_fail_removes_marker(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #3 (fresh case): a settings write failing on a FIRST inject (no prior marker) removes the
    marker we just added — no orphan marker, no partial settings."""
    ws = _workspace(tmp_path)  # no owner model, no marker
    orig = ma._write_json

    def _fail_on_settings(path, data):
        if path.name == "settings.local.json":
            raise OSError("disk full")
        return orig(path, data)

    monkeypatch.setattr(ma, "_write_json", _fail_on_settings)
    with pytest.raises(OSError):
        ma.inject_model(_cfg(), PROJECT, ws, FABLE)
    assert not _marker(home).exists()   # rolled back
    assert not _settings(ws).exists()   # no partial write


def test_clear_unreadable_settings_preserves_marker(home: Path, tmp_path: Path) -> None:
    """R3-A: if settings is transiently unreadable/corrupt at clear time, the marker must NOT be
    consumed (else the injected tier is stranded with no marker to ever restore the owner
    baseline). Once settings is readable again, clear works."""
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    _settings(ws).write_text("}{corrupt")  # unreadable at clear time
    assert ma.clear_model(_cfg(), PROJECT) is False   # state unknown → skip
    assert _marker(home).exists()                     # marker PRESERVED (not consumed)
    _write_settings(ws, {"model": OPUS})              # settings readable again
    assert ma.clear_model(_cfg(), PROJECT) is True    # now it can act
    assert not _settings(ws).exists() and not _marker(home).exists()


def test_clear_missing_settings_consumes_marker(home: Path, tmp_path: Path) -> None:
    """R3-A boundary: a genuinely MISSING settings file (distinct from unreadable) → the injected
    model went with the file, so it is safe to consume the marker."""
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    _settings(ws).unlink()  # file gone
    assert ma.clear_model(_cfg(), PROJECT) is False  # nothing to restore
    assert not _marker(home).exists()                # but marker consumed (state was determinable)


def test_spawn_lock_timeout_fail_closed(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-B: an actuator-lock timeout (LockAcquisitionError, a RuntimeError subclass, NOT
    OSError/ValueError) on a --model inject must fail-closed cleanly, not bubble a traceback."""
    from handoff_fanout import atomic

    ws = _workspace(tmp_path)

    def _boom(*_a, **_k):
        raise atomic.LockAcquisitionError("lock held")

    monkeypatch.setattr(ma, "inject_model", _boom)
    rc = _spawn(ws, "wh-lock", "--model", OPUS)
    assert rc == spawn.EXIT_FAIL_CLOSED
    assert not (home / PROJECT / "queue" / "wh-lock.uri").exists()


def test_actuator_lock_serializes_inject_clear(home: Path, tmp_path: Path) -> None:
    """R2 #1: inject/clear go through the dedicated actuator flock (a .model-actuator.lock anchor is
    created) — sanity that the lock path doesn't break the happy path or deadlock."""
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    assert (home / PROJECT / ".model-actuator.lock").exists()  # flock anchor created
    assert ma.clear_model(_cfg(), PROJECT) is True             # re-acquires the same lock, no deadlock
    assert not _settings(ws).exists()


def test_clear_corrupt_marker_unlinks(home: Path, tmp_path: Path) -> None:
    """F5 (workflows P2): a corrupt marker must be unlinked so it stops making every later
    closeout a silent no-op (which would leak the injected tier forever)."""
    ws = _workspace(tmp_path)
    ma.inject_model(_cfg(), PROJECT, ws, OPUS)
    _marker(home).write_text("{ truncated corrupt marker")  # simulate a torn/tampered marker
    assert ma.clear_model(_cfg(), PROJECT) is False  # can't know what to restore
    assert not _marker(home).exists()  # but the bad marker is gone (leak won't persist forever)
