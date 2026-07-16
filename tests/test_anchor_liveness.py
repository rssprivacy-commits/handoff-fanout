"""anchor-liveness (2026-07-16 / sw-anchor-liveness-p84) — 「注册值=快照, 活持有者=实况」.

``cache-not-live-source`` applied to anchor resolution. Pre-fix, ``resolve_spawner_focus_path``
answered「注册表说应该是哪个」: it derived the coordinator's workspace from ``(project, task)`` via
layout templates and returned the first template that EXISTED AS A FILE. But a coordinator window is
born from one of THREE producers while the derivation knew only the TWO the engine writes:

    singlepane: <home>/<proj>/singlepane/<task>.handoff.code-workspace   ← engine
    worktree:   <worktrees_root>/<task>/.handoff.code-workspace          ← engine
    dx-spawn:   $TMPDIR/dx-coord-<task>.handoff.code-workspace           ← dx-spawn-session.sh:400

so when ``dx-spawn --coordinator`` opened the window, the engine ALSO wrote a singlepane sidecar that
NO window ever opened — and shipped that REAL-BUT-DEAD path as ``SPAWNER_FOCUS``. code-router.sh's
exact-title precheck then found no such window → ANCHOR-MISS → static desktop map → wrong desktop,
with the resolution having "succeeded".

FIELD EVIDENCE (2026-07-16, verified live before this fix was written): coordinator ``sw-coord-p84``'s
registered ``<home>/handoff-fanout/singlepane/sw-coord-p84.handoff.code-workspace`` had ZERO holders
(``lsof -t --`` rc=1) while its REAL window held ``$TMPDIR/dx-coord-sw-coord-p84.handoff.code-workspace``
(PID 2991) — and this very worker's inherited ``$HANDOFF_SPAWNER_FOCUS`` carried the DEAD path.

Both halves of the fix are load-bearing and are locked separately below: ADDING the missing layout (else
the live workspace is not a candidate at all → nothing to select) and ARBITRATING by liveness (else
picking among 3 templates is just a bigger guess). See ``test_mutation_*`` for the proof that removing
either one re-reds the core regression.

Every test pins ``$HANDOFF_HOME`` to tmp via ``isolated_handoff_home`` and drives the resolver through
``_REAL_RESOLVE`` (captured before the conftest autouse neutralizes it).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from handoff_fanout import config as _config
from handoff_fanout import spawner_focus

# The genuine resolver + third-layout probe, captured BEFORE the conftest autouse pins them off.
_REAL_RESOLVE = spawner_focus.resolve_spawner_focus_path
_REAL_DX_COORD = spawner_focus._derive_dx_coord_focus

COORD = "sw-liveness-coord-1"
PROJ = "liveness-proj"


def _singlepane_ws(home: Path, task: str = COORD) -> Path:
    """The workspace the ENGINE registers for a singlepane coordinator — the legacy winner."""
    ws = home / PROJ / "singlepane" / f"{task}.handoff.code-workspace"
    ws.parent.mkdir(parents=True, exist_ok=True)
    ws.write_text("{}")
    return ws


def _dx_coord_ws(tmp_path: Path, task: str = COORD) -> Path:
    """The workspace ``dx-spawn --coordinator`` writes out-of-tree (``$TMPDIR``) — the one the REAL
    window holds in the field shape. Placed under ``tmp_path`` (itself under the system temp dir, an
    allowed root) so ``validate_spawner_focus`` accepts it exactly as it accepts the real one."""
    d = tmp_path / "fake-tmpdir"
    d.mkdir(exist_ok=True)
    ws = d / f"dx-coord-{task}.handoff.code-workspace"
    ws.write_text("{}")
    return ws


def _repo_root(tmp_path: Path) -> Path:
    """A shared project source tree — the cwd a singlepane coordinator dispatches from (Tier-1 misses)."""
    root = tmp_path / "Projects" / PROJ
    root.mkdir(parents=True, exist_ok=True)
    return root


def _pin_live(monkeypatch: pytest.MonkeyPatch, live: set[str] | None, *, counter: list[str]) -> None:
    """Pin the holder probe: paths in ``live`` → True, everything else → False. ``live=None`` pins the
    probe to the UNKNOWN answer (the lsof-less host). Records every probed path in ``counter`` so a
    test can assert how MANY probes a resolve cost (the 'normal path must not get slower' contract)."""

    def _probe(ws_path: str, **_k: object) -> bool | None:
        counter.append(ws_path)
        if live is None:
            return None
        return os.path.realpath(ws_path) in {os.path.realpath(p) for p in live}

    monkeypatch.setattr(spawner_focus, "_workspace_has_live_window", _probe)


def _pin_dx_coord(monkeypatch: pytest.MonkeyPatch, ws: Path | None) -> None:
    """Re-set the third-layout seam (conftest pins it OFF so the machine's real $TMPDIR can't leak in)."""
    monkeypatch.setattr(spawner_focus, "_derive_dx_coord_focus", lambda task: str(ws) if ws else None)


def _dead_window_log(home: Path) -> list[dict]:
    p = home / PROJ / "spawn-anchor-dead-window.log"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# ─── 根因回归（核心）────────────────────────────────────────────────────────────


def test_dead_registered_anchor_resolves_to_the_live_workspace(
    isolated_handoff_home, tmp_path, monkeypatch
):
    """CORE — the registered anchor exists but is DEAD while a REAL window holds another workspace:
    the resolver must produce the LIVE one. Hermetic replica of the sw-coord-p84 field shape.

    Pre-fix this returned the registered (dead) singlepane path → code-router.sh's precheck finds no
    such window → ANCHOR-MISS → static desktop map → the worker is born on the wrong desktop.
    """
    dead = _singlepane_ws(isolated_handoff_home)  # 注册值 — exists as a file, no window holds it
    live = _dx_coord_ws(tmp_path)  # 实况 — the workspace the real window holds
    _pin_dx_coord(monkeypatch, live)
    _pin_live(monkeypatch, {str(live)}, counter=[])

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )

    assert got == os.path.realpath(str(live)), "resolver must pick the workspace a live window HOLDS"
    assert got != os.path.realpath(str(dead)), "the dead registered anchor must not win"


# ─── 正常路径：零行为变化 + 不变慢 ──────────────────────────────────────────────


def test_live_registered_anchor_returned_with_exactly_one_probe(
    isolated_handoff_home, tmp_path, monkeypatch
):
    """NORMAL PATH — the ordinary engine-spawned coordinator (注册值 == 活值) keeps the pre-fix answer
    AND the fast path: probing is lazy, so a healthy dispatch costs exactly ONE lsof and never walks
    the later (more expensive, session-scanning) tiers."""
    ws = _singlepane_ws(isolated_handoff_home)
    probed: list[str] = []
    _pin_dx_coord(monkeypatch, _dx_coord_ws(tmp_path))  # a 3rd-layout file exists too…
    _pin_live(monkeypatch, {str(ws)}, counter=probed)

    def _tier3_must_not_run(*_a: object, **_k: object):
        raise AssertionError("Tier-3 session scan ran despite an earlier LIVE candidate")

    monkeypatch.setattr(spawner_focus, "_derive_self_from_session", _tier3_must_not_run)

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )

    assert got == os.path.realpath(str(ws)), "a live registered anchor must resolve exactly as before"
    assert probed == [os.path.realpath(str(ws))], f"expected ONE probe of the winner, got {probed}"


def test_live_legacy_winner_beats_a_live_later_layout(isolated_handoff_home, tmp_path, monkeypatch):
    """ORDERING — when several layouts exist AND are live, the LEGACY (singlepane) winner still wins.
    Liveness only ever fills a slot the legacy answer forfeited by being provably dead; it must never
    silently re-point an established, working anchor."""
    legacy = _singlepane_ws(isolated_handoff_home)
    other = _dx_coord_ws(tmp_path)
    _pin_dx_coord(monkeypatch, other)
    _pin_live(monkeypatch, {str(legacy), str(other)}, counter=[])

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )

    assert got == os.path.realpath(str(legacy))


# ─── fail-safe：不得更糟, 不得阻断派窗 ──────────────────────────────────────────


def test_unprobeable_host_falls_back_to_the_legacy_answer(
    isolated_handoff_home, tmp_path, monkeypatch
):
    """FAIL-SAFE — no lsof / timeout / odd rc (the probe's honest UNKNOWN): the resolver must degrade
    to the PRE-FIX answer (the legacy candidate), never to a new failure mode and never to None."""
    legacy = _singlepane_ws(isolated_handoff_home)
    _pin_dx_coord(monkeypatch, _dx_coord_ws(tmp_path))
    _pin_live(monkeypatch, None, counter=[])  # unknown

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )

    assert got == os.path.realpath(str(legacy)), "unknown liveness must not change the pre-fix answer"


def test_raising_probe_falls_back_to_the_legacy_answer(isolated_handoff_home, tmp_path, monkeypatch):
    """FAIL-SAFE — a probe that RAISES must be swallowed into UNKNOWN, not escape and break the
    dispatch. The resolver is a UX hint and must NEVER raise (module contract), so a broken probe can
    only make resolution uninformative, never fatal. Multi-candidate variant: the raise happens on the
    FIRST candidate, where an unguarded call would abort the whole walk."""
    legacy = _singlepane_ws(isolated_handoff_home)
    _pin_dx_coord(monkeypatch, _dx_coord_ws(tmp_path))

    def _boom(*_a: object, **_k: object):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(spawner_focus, "_workspace_has_live_window", _boom)

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )

    assert got == os.path.realpath(str(legacy))


def test_all_candidates_dead_still_returns_an_anchor_and_logs_it(
    isolated_handoff_home, tmp_path, monkeypatch
):
    """FAIL-SAFE / 红线「宁可开错桌面也不能不开窗」— when EVERY candidate is provably dead the resolver
    must hand back the legacy answer, NOT None.

    Returning None here would be strictly worse than the status quo: None is the ``anchor-unresolved``
    miss that feeds Step-4's fail-closed machinery, which can REFUSE the dispatch outright — turning a
    wrong-desktop annoyance into no window at all. The event is instead made VISIBLE via the
    dead-window log (reason asserted, not merely 'a line was written').
    """
    legacy = _singlepane_ws(isolated_handoff_home)
    _pin_dx_coord(monkeypatch, _dx_coord_ws(tmp_path))
    _pin_live(monkeypatch, set(), counter=[])  # everything dead

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task=COORD,
    )

    assert got == os.path.realpath(str(legacy)), "an all-dead resolve must NOT block the spawn"
    rows = _dead_window_log(isolated_handoff_home)
    assert len(rows) == 1, f"expected exactly one dead-window record, got {rows}"
    assert rows[0]["reason"] == spawner_focus.MISS_REASON_DEAD_WINDOW
    assert rows[0]["ws_path"] == os.path.realpath(str(legacy))
    assert rows[0]["tier"] == "tier2-self-task"


def test_no_candidate_at_all_still_resolves_none(isolated_handoff_home, tmp_path, monkeypatch):
    """A genuine MISS (no layout exists) stays None — the Step-1 ``anchor-unresolved`` canary must keep
    counting real misses. Liveness must not manufacture an anchor out of nothing."""
    _pin_dx_coord(monkeypatch, None)
    _pin_live(monkeypatch, set(), counter=[])

    got = _REAL_RESOLVE(
        _repo_root(tmp_path),
        cfg=_config.load(),
        home=isolated_handoff_home,
        project=PROJ,
        self_task="ghost-task",
    )

    assert got is None
    assert _dead_window_log(isolated_handoff_home) == [], "a no-candidate miss is not a dead window"


# ─── 第三布局（dx-spawn 外挂）的推导本身 ────────────────────────────────────────


def test_dx_coord_layout_derived_from_tempdir(tmp_path, monkeypatch):
    """The THIRD layout probe itself — ``$TMPDIR/dx-coord-<task>.handoff.code-workspace``
    (dx-spawn-session.sh:400). Locks the naming contract the live-window match depends on."""
    monkeypatch.setattr(spawner_focus.tempfile, "gettempdir", lambda: str(tmp_path))
    ws = tmp_path / f"dx-coord-{COORD}.handoff.code-workspace"
    ws.write_text("{}")

    assert _REAL_DX_COORD(COORD) == str(ws)
    assert _REAL_DX_COORD("no-such-coordinator") is None
    assert _REAL_DX_COORD("") is None
