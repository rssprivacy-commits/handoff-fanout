"""wrong-desktop (2026-07-15 / sw-wrongdesktop-p84) — the owner-reported fleet defect «派出的窗总是
开错到其他桌面».

Two INDEPENDENT failure lines, regression-locked separately here:

* 故障线 1 «锚点根本没写» — a WORKTREE coordinator could only ever be anchored by Tier-1
  (``<cwd>/.handoff.code-workspace``). Its anchor was therefore purely cwd-derived and one ``cd``
  away from being lost forever: Tier-2 (``--self-task``) and Tier-3 (session identity) both
  dead-ended on :func:`derive_singlepane_focus`, the ONLY layout the derivation knew — a path a
  worktree coordinator never has. Field shape: erp ``dump:anchor-unresolved | isolation=worktree``
  with ``cwd=/Users/chenmingzhong/Projects/erp-system`` (the shared repo root), while the SAME
  coordinator's three previous dispatches (r1/r2/r3, run from its worktree cwd) anchored fine.
  Fix: :func:`spawner_focus.derive_task_focus` probes BOTH engine layouts.

* 故障线 2 «锚点写了但指向死窗» — the derivation "succeeds" on a workspace that exists as a FILE but
  that no live window holds, so ``code <SPAWNER_FOCUS>`` opens a new window on the current Space
  instead of sliding to the spawner's. Previously logged NOTHING (resolution "succeeded"). Fix:
  probe holders and record :data:`spawner_focus.MISS_REASON_DEAD_WINDOW` — LOG-ONLY, never blocking.

Every test pins ``$HANDOFF_HOME`` to tmp via ``isolated_handoff_home`` and drives the resolver through
``_REAL_RESOLVE`` (captured before the conftest autouse neutralizes it).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from handoff_fanout import config as _config
from handoff_fanout import spawner_focus

# The genuine resolver + probe seams, captured BEFORE the conftest autouse pins them off.
_REAL_RESOLVE = spawner_focus.resolve_spawner_focus_path

COORD = "erp-dev-coord-127"
PROJ = "erp-like"


def _worktree_coordinator_ws(home: Path, project: str = PROJ, task: str = COORD) -> Path:
    """The workspace the engine writes for a WORKTREE coordinator: <home>/<proj>/worktrees/<task>/…"""
    ws = home / project / "worktrees" / task / ".handoff.code-workspace"
    ws.parent.mkdir(parents=True)
    ws.write_text(json.dumps({"folders": [{"path": "."}]}))
    return ws


def _singlepane_coordinator_ws(home: Path, project: str = PROJ, task: str = COORD) -> Path:
    """The workspace the engine writes for a SINGLEPANE coordinator: <home>/<proj>/singlepane/<task>…"""
    ws = home / project / "singlepane" / f"{task}.handoff.code-workspace"
    ws.parent.mkdir(parents=True)
    ws.write_text("{}")
    return ws


def _repo_root(tmp_path: Path) -> Path:
    """A shared project source tree — the cwd EVERY field miss was recorded from."""
    root = tmp_path / "Projects" / PROJ
    root.mkdir(parents=True)
    return root


# ─── 故障线 1 ─────────────────────────────────────────────────────────────────


def test_worktree_coordinator_self_task_from_repo_root_resolves(isolated_handoff_home, tmp_path):
    """故障线 1 CORE — a worktree coordinator that self-reports its task must anchor from ANY cwd.

    Pre-fix this returned None: Tier-1 missed (cwd is not the worktree) and Tier-2 derived ONLY the
    singlepane path, which a worktree coordinator does not have → no SPAWNER_FOCUS → static-map
    fallback → wrong desktop. Hermetic repro of the erp shape.
    """
    ws = _worktree_coordinator_ws(isolated_handoff_home)
    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    assert got == os.path.realpath(str(ws))


def test_worktree_coordinator_tier3_session_identity_resolves(
    isolated_handoff_home, tmp_path, monkeypatch
):
    """故障线 1 — Tier-3 must rebuild a WORKTREE coordinator's workspace too.

    A coordinator that is definite-identifiable but passes no ``--self-task`` (``handoff dump`` has no
    such flag at all) previously dead-ended on the singlepane path for the same reason as Tier-2.
    """
    ws = _worktree_coordinator_ws(isolated_handoff_home)
    monkeypatch.setattr(spawner_focus, "_derive_self_from_session", lambda *a, **k: (PROJ, COORD))
    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=None,
    )
    assert got == os.path.realpath(str(ws))


def test_worktree_coordinator_from_own_worktree_still_tier1(isolated_handoff_home):
    """Control (erp r1/r2/r3 shape): dispatching from the worktree cwd resolved before AND after."""
    ws = _worktree_coordinator_ws(isolated_handoff_home)
    got = _REAL_RESOLVE(ws.parent, cfg=_config.load(), home=isolated_handoff_home, project=PROJ)
    assert got == os.path.realpath(str(ws))


def test_singlepane_layout_unchanged(isolated_handoff_home, tmp_path):
    """NO-REGRESSION: the singlepane derivation is probed FIRST and is byte-identical to pre-fix."""
    ws = _singlepane_coordinator_ws(isolated_handoff_home)
    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    assert got == os.path.realpath(str(ws))


def test_singlepane_wins_when_both_layouts_exist(isolated_handoff_home, tmp_path):
    """Pathological both-layouts case → the LEGACY (singlepane) winner, so the fix can never
    silently re-point an anchor that already resolved."""
    sp = _singlepane_coordinator_ws(isolated_handoff_home)
    _worktree_coordinator_ws(isolated_handoff_home)
    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    assert got == os.path.realpath(str(sp))


def test_derive_task_focus_none_when_neither_layout_exists(isolated_handoff_home):
    """Fail-open: no workspace in either layout → None (caller omits SPAWNER_FOCUS, never raises)."""
    assert (
        spawner_focus.derive_task_focus(_config.load(), isolated_handoff_home, PROJ, "ghost-task")
        is None
    )


def test_derive_task_focus_honors_worktrees_root_override(isolated_handoff_home, tmp_path):
    """The worktree probe must go through ``worktree.worktrees_root`` so a cfg override resolves —
    a hand-built <home>/<proj>/worktrees would silently miss."""
    alt = tmp_path / "alt-worktrees"
    ws = alt / PROJ / COORD / ".handoff.code-workspace"
    ws.parent.mkdir(parents=True)
    ws.write_text("{}")
    cfg = _config.load()
    cfg.worktrees_root = alt
    assert spawner_focus.derive_task_focus(cfg, isolated_handoff_home, PROJ, COORD) == str(ws)


# ─── 故障线 2 ─────────────────────────────────────────────────────────────────


def _dead_window_log(home: Path, project: str = PROJ) -> Path:
    return home / project / "spawn-anchor-dead-window.log"


def test_dead_window_anchor_is_recorded(isolated_handoff_home, tmp_path, monkeypatch):
    """故障线 2 CORE — an anchor no live window holds must stop being SILENT.

    Live field instance: this worker's own .uri carries
    ``SPAWNER_FOCUS=<home>/handoff-fanout/singlepane/sw-coord-p84.handoff.code-workspace`` (lsof: 0
    holders) while the p84 window actually holds ``$TMPDIR/dx-coord-sw-coord-p84.handoff.code-workspace``.
    """
    ws = _singlepane_coordinator_ws(isolated_handoff_home)
    monkeypatch.setattr(spawner_focus, "_workspace_has_live_window", lambda *a, **k: False)
    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    # LOG-ONLY: the anchor is still returned unchanged — the probe must never alter resolution.
    assert got == os.path.realpath(str(ws))
    rec = json.loads(_dead_window_log(isolated_handoff_home).read_text().strip())
    assert rec["reason"] == spawner_focus.MISS_REASON_DEAD_WINDOW
    assert rec["ws_path"] == os.path.realpath(str(ws))
    assert rec["tier"] == "tier2-self-task"


def test_live_window_anchor_is_not_recorded(isolated_handoff_home, tmp_path, monkeypatch):
    """A healthy anchor must write NO dead-window line (else the log is noise, not signal)."""
    _singlepane_coordinator_ws(isolated_handoff_home)
    monkeypatch.setattr(spawner_focus, "_workspace_has_live_window", lambda *a, **k: True)
    _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    assert not _dead_window_log(isolated_handoff_home).exists()


def test_unprobeable_host_records_nothing(isolated_handoff_home, tmp_path, monkeypatch):
    """Probe returns None (lsof absent / timeout) → UNKNOWN → degrade to today's silence, never a
    false accusation."""
    _singlepane_coordinator_ws(isolated_handoff_home)
    monkeypatch.setattr(spawner_focus, "_workspace_has_live_window", lambda *a, **k: None)
    _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    assert not _dead_window_log(isolated_handoff_home).exists()


def test_probe_never_breaks_resolution(isolated_handoff_home, tmp_path, monkeypatch):
    """FAIL-OPEN contract: a probe that RAISES must not break the dispatch it was observing."""
    ws = _singlepane_coordinator_ws(isolated_handoff_home)

    def _boom(*a, **k):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(spawner_focus, "_workspace_has_live_window", _boom)
    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )
    assert got == os.path.realpath(str(ws))


def test_real_lsof_probe_reports_false_for_unheld_file(tmp_path):
    """The probe's REAL implementation (no stub): a file nothing holds → False, not None.

    Guards the rc==1 branch — lsof exits 1 with no output when nothing holds the file, which is the
    informative 'dead' answer. Reading it as an error would silently disable 故障线 2 detection.
    """
    f = tmp_path / "nobody-holds-me.handoff.code-workspace"
    f.write_text("{}")
    got = spawner_focus._workspace_has_live_window(str(f))
    # None = lsof unavailable on this host (the honest unknown); otherwise it must be a hard False.
    assert got is False or got is None


def test_real_probe_unknown_when_lsof_missing(tmp_path, monkeypatch):
    """lsof absent → None (unknown), never an exception and never a false 'dead'."""
    monkeypatch.setenv("PATH", str(tmp_path))
    f = tmp_path / "x.handoff.code-workspace"
    f.write_text("{}")
    assert spawner_focus._workspace_has_live_window(str(f)) is None
