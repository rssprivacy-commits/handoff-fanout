"""Shared pytest fixtures."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def no_pbcopy_during_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defense-in-depth: fail loudly if any test lets ``pbcopy`` escape.

    ``dump._maybe_pbcopy`` already short-circuits when ``PYTEST_CURRENT_TEST``
    is set, but this autouse wrapper around ``subprocess.Popen`` is the
    sentinel: any future code path (or test that monkey-patches the guard
    away) that pipes into ``pbcopy`` raises here instead of silently
    overwriting the user's clipboard.

    Non-``pbcopy`` ``Popen`` calls (git, osascript, etc.) pass through to
    the real implementation untouched.
    """
    real_popen = subprocess.Popen

    def guarded_popen(argv, *args, **kwargs):
        first = None
        if isinstance(argv, list | tuple) and argv:
            first = str(argv[0])
        elif isinstance(argv, str):
            first = argv.split()[0] if argv.split() else None
        if first and "pbcopy" in first.rsplit("/", 1)[-1]:
            raise AssertionError(
                f"pbcopy escaped during pytest run: argv={argv!r}. "
                "dump._maybe_pbcopy should have suppressed this — check "
                "PYTEST_CURRENT_TEST handling or new clipboard call sites."
            )
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)


@pytest.fixture(autouse=True)
def neutralize_ambient_audit_mandate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin ``HANDOFF_AUDIT_MANDATE`` OFF by default so the suite is hermetic.

    Once Phase D flips the mandate on globally (``~/.zshenv`` +
    ``launchctl setenv`` + the LaunchAgent plist), any dev/CI shell inherits
    ``HANDOFF_AUDIT_MANDATE=1``. Tests that exercise the *recorder-only* dump
    path (retro, autoclose, heartbeat, clipboard, Phase A) assert OFF behavior
    and must not read the ambient flag. Tests that need the gate enforced
    (``test_audit_gate_phase_b``) ``monkeypatch.setenv`` it to ``"1"``
    themselves, which runs after this autouse delenv and wins.
    """
    monkeypatch.delenv("HANDOFF_AUDIT_MANDATE", raising=False)


@pytest.fixture(autouse=True)
def neutralize_spawner_self_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the mp-locate-return SPAWNER_FOCUS self-identification OFF by default so the suite is
    hermetic.

    ``spawn``/``dump`` fall back to ``spawner_focus.resolve_spawner_focus_path(os.getcwd(), ...)`` when
    the CLI/env focus path is absent. Running the suite from INSIDE a worktree, ``os.getcwd()`` carries
    a real ``.handoff.code-workspace`` UNDER ``~/.claude-handoff`` (an allowed root that
    ``validate_spawner_focus`` honors regardless of the test's tmp HANDOFF_HOME) — so the resolver would
    emit a machine-dependent ``SPAWNER_FOCUS=`` line, breaking determinism / byte-compat assertions.
    Monkeypatching the function to ``None`` makes dump/spawn behave as if no self-identified focus
    exists. Tests that exercise the resolver ITSELF call the real implementation captured before this
    autouse runs (see ``test_spawner_focus._REAL_RESOLVE``); tests that want dump/spawn to see a focus
    re-``monkeypatch.setattr`` it, which wins (runs after).

    spawn-unification Step 2: the resolver's NEW Tier-3 (``_derive_self_from_session`` → the shared
    ``dx_session_role`` resolver) is ALSO pinned OFF here — otherwise a ``_REAL_RESOLVE`` test (which
    runs the real resolver) would scan the machine's real ``~/.claude-handoff`` for the dispatching
    coordinator's identity, breaking hermeticity / determinism. Dedicated Tier-3 tests re-set this seam
    to a controlled ``(project, task)`` (which wins, running after).

    wrong-desktop 故障线 2 (2026-07-15): the resolver's dead-window probe (``_workspace_has_live_window``
    → an ``lsof`` subprocess per resolve) is pinned to ``None`` (= unknown → never logs) so the suite
    neither shells out once per spawn/dump test nor lets a tmp workspace's real holder state leak into
    assertions. Dedicated probe tests re-set this seam (which wins, running after). Pinning it to
    ``None`` (unknown) ALSO keeps the anchor-liveness resolver on its pre-fix answer (unknown → the
    legacy candidate wins), so every pre-existing expectation stays valid unchanged.

    anchor-liveness (2026-07-16): the THIRD layout probe (``_derive_dx_coord_focus`` →
    ``$TMPDIR/dx-coord-<task>.handoff.code-workspace``) is pinned OFF because it reads the machine's
    REAL temp dir, which a tmp ``$HANDOFF_HOME`` does NOT isolate — a live ``dx-spawn --coordinator``
    workspace whose task merely COLLIDES with a test's task id would otherwise leak in as a candidate
    (the machine really does carry e.g. ``dx-coord-erp-dev-coord-128…`` while the suite uses
    ``erp-dev-coord-127``). Dedicated layout tests re-set this seam to a tmp path (which wins, running
    after).
    """
    from handoff_fanout import spawner_focus as _sf

    monkeypatch.setattr(_sf, "resolve_spawner_focus_path", lambda *a, **k: None)
    monkeypatch.setattr(_sf, "_derive_self_from_session", lambda *a, **k: None)
    monkeypatch.setattr(_sf, "_workspace_has_live_window", lambda *a, **k: None)
    monkeypatch.setattr(_sf, "_derive_dx_coord_focus", lambda *a, **k: None)


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Initialise a throwaway git repo in ``tmp_path`` and chdir into it.

    The repo is configured with a deterministic user identity so commits
    succeed under CI (which doesn't have a global git user by default).
    """
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@handoff-fanout.local"], cwd=tmp_path, check=True
    )
    subprocess.run(["git", "config", "user.name", "handoff-fanout test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    yield tmp_path


@pytest.fixture
def isolated_handoff_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point HANDOFF_HOME at a tmp dir so tests never touch the real user's state."""
    home = tmp_path / "handoff"
    home.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    # Make sure no stale safe-commit lock path leaks in from the user env.
    monkeypatch.delenv("HANDOFF_SAFE_COMMIT_LOCK", raising=False)
    monkeypatch.delenv("HANDOFF_SAFE_COMMIT_BYPASS", raising=False)
    return home
