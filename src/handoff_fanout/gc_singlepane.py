"""``handoff gc-singlepane`` — janitor for STALE singlepane *coordinator* sidecars
(focusjump-fix 2026-06-15 / S4 — hygiene, NON-correctness path).

WHY (the L2 backlog): singlepane succession never cleaned its predecessors, so a project's
``queue/`` accumulates ``<task>.singlepane`` sidecars (p10–p26 all still ``active``, all pointing
at the SAME shared repo cwd) plus their out-of-tree ``singlepane/<task>.handoff.code-workspace``
files. That backlog is what makes the SHARED identity resolver
(``dx_session_role._scan_singlepane_supervisor``) ambiguous. The CORRECTNESS fix is the resolver's
own「唯一化或失败」(S1) + succession writing the predecessor ``.done`` going forward (S2); this GC
is the one-shot + ongoing *hygiene* that drains the backlog so the resolver can resolve UNIQUELY
again and ``dx-spawn`` auto-derive (S3) starts working.

🔴 SAFETY (codex/deepseek — highest-risk item = never delete a LIVE coordinator's focus file):
  * A candidate must be NOT-LIVE — proven by a cross-Space VS Code window probe (Quartz
    ``CGWindowListCopyWindowInfo`` over ALL Spaces, owner ``Code``; the established ``winlist``
    binary is preferred when present). Liveness is matched by the task token bounded in the window
    title (so ``sw-coord-p1`` never matches ``…sw-coord-p12…``).
  * FAIL-SAFE: if the liveness probe is unavailable / fails (returns ``None``) NOTHING is eligible
    and ``--execute`` aborts — when we can't prove deadness we never delete (so a running
    coordinator, e.g. sw-coord-p26, is protected even if it isn't passed via ``--protect``).
  * NOT mtime-alone (deepseek: a slow-updating live coordinator would be mis-judged) — liveness is
    the binding gate; ``--retention-days`` is only a conservative buffer ON TOP of not-live.
  * REVERSIBLE: ``--execute`` QUARANTINES (moves files under ``<home>/_gc_quarantine/<stamp>/``
    preserving the relative path), never ``unlink`` — even a mistake is restorable.
  * dry-run by DEFAULT; ``--protect <task>`` (repeatable) for belt-and-suspenders.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

from handoff_fanout import config as _config
from handoff_fanout import ledger as _ledger

# ─── HF-v2 Phase 1b event ledger (additive shadow observer, C0 boundary) ────────
#
# ``docs/ledger-writer-census.md`` §1.1 — GC quarantine's ``shutil.move`` was the census's
# ``queue.singlepane`` uncovered-writer finding (op=quarantine). Mirrors dump.py's own
# ``_lref`` (same signature/semantics).


def _lref(cfg: _config.Config | None, project: str, task: str, kind: str) -> _ledger.LedgerWrite | None:
    # ``cfg is None`` ⇒ ``main``'s DEFENSIVE ``_config.load()`` swallowed a config error
    # unrelated to the ledger (e.g. a malformed ``baseline_hooks`` entry → ``KeyError``) — the
    # shadow observer stays silent-OFF, never crashing this safety-critical GC path.
    if cfg is None or not cfg.ledger_enabled_for(project):
        return None
    if not _ledger.is_spool_ready_cached(cfg.home, project):
        return None
    return _ledger.LedgerWrite(home=cfg.home, project=project, task=task, kind=kind, writer="gc_singlepane.py")


# VS Code's Quartz ``kCGWindowOwnerName`` is "Code"; include common variants defensively.
_CODE_OWNER_NAMES = {"Code", "Code - Insiders", "Visual Studio Code", "Electron"}
# Only coordinator (succession) sidecars feed the resolver ambiguity → scope GC to them.
_SUPERVISOR_ROLE = "supervisor_succession"
_DEFAULT_RETENTION_DAYS = 1.0


def _live_code_window_titles() -> list[str] | None:
    """All VS Code window titles across ALL Spaces, or ``None`` when the probe is unavailable.

    Preference order: the established ``winlist`` binary (the system's trusted cross-Space liveness
    primitive — same one the focus-jump return-anchor uses) → Quartz directly. ``None`` on any total
    failure so the caller FAILS SAFE (refuses to GC when liveness can't be proven). Module-level so
    tests monkeypatch it deterministically (no real windows needed)."""
    titles = _winlist_titles()
    if titles is not None:
        return titles
    return _quartz_titles()


def _winlist_titles() -> list[str] | None:
    import os
    import subprocess

    binp = os.environ.get("HANDOFF_WINLIST_BIN") or os.path.expanduser(
        "~/Projects/dharmaxis/scripts/vscode-spaces/winlist"
    )
    if not (os.path.isfile(binp) and os.access(binp, os.X_OK)):
        return None
    try:
        out = subprocess.run(
            [binp, "Code", "--all"], capture_output=True, text=True, timeout=10
        )
        if out.returncode != 0:
            return None
        data = json.loads(out.stdout or "[]")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    return [str((w or {}).get("title") or "") for w in data]


def _quartz_titles() -> list[str] | None:
    try:
        import Quartz  # type: ignore
    except Exception:
        return None
    try:
        opts = Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements
        infos = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
        if infos is None:
            return None
        out: list[str] = []
        for w in infos:
            if (w.get("kCGWindowOwnerName") or "") in _CODE_OWNER_NAMES:
                out.append(str(w.get("kCGWindowName") or ""))
        return out
    except Exception:
        return None


def _task_is_live(task: str, titles: list[str]) -> bool:
    """A window title carries the task as a ``·``-delimited token (``<proj>·<task>·<role>·<nonce>``
    or ``🧭中枢·<task>``). Match the task bounded by non-``[A-Za-z0-9-]`` so ``sw-coord-p1`` does NOT
    match ``…sw-coord-p12…`` (the substring trap)."""
    pat = re.compile(r"(?<![A-Za-z0-9-])" + re.escape(task) + r"(?![A-Za-z0-9-])")
    return any(pat.search(t) for t in titles)


def _iter_supervisor_sidecars(root: Path, project: str | None):
    """Yield ``(project_name, queue_dir, sidecar_path, data)`` for every active (no ``.done``)
    ``supervisor_succession`` singlepane sidecar."""
    if not root.exists():
        return
    for proj_dir in sorted(root.iterdir()):
        if not proj_dir.is_dir() or proj_dir.name in {"locks", "_recovery", "_gc_quarantine"}:
            continue
        if project is not None and proj_dir.name != project:
            continue
        queue_dir = proj_dir / "queue"
        if not queue_dir.is_dir():
            continue
        for sp in sorted(queue_dir.glob("*.singlepane")):
            try:
                data = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict) or data.get("role") != _SUPERVISOR_ROLE:
                continue
            yield proj_dir.name, queue_dir, sp, data


def find_gc_candidates(
    root: Path,
    *,
    project: str | None = None,
    retention_days: float = _DEFAULT_RETENTION_DAYS,
    protect: set[str] | None = None,
    live_titles: list[str] | None,
    now: float | None = None,
) -> list[dict]:
    """Pure candidate finder (no I/O beyond reads; ``live_titles``/``now`` injected → fully testable).

    A stale supervisor sidecar is eligible IFF ALL hold:
      * its task is NOT in ``protect``;
      * liveness is KNOWN (``live_titles is not None``) AND no live window carries the task
        (``live_titles is None`` → liveness UNKNOWN → NOT eligible, fail-safe);
      * terminal-or-aged: a ``<task>.done`` exists OR the sidecar mtime age ≥ ``retention_days``.

    Record: ``{project, task, reason, sidecar: Path, workspace: Path | None}``.
    """
    protect = protect or set()
    now = time.time() if now is None else now
    out: list[dict] = []
    for proj_name, queue_dir, sp, data in _iter_supervisor_sidecars(root, project):
        task = sp.name[: -len(".singlepane")]
        if task in protect:
            continue
        if live_titles is None or _task_is_live(task, live_titles):
            continue  # live OR liveness-unknown → never a candidate (fail-safe)
        has_done = (queue_dir / f"{task}.done").exists()
        try:
            age_days = (now - sp.stat().st_mtime) / 86400.0
        except OSError:
            age_days = 0.0
        if not (has_done or age_days >= retention_days):
            continue  # young + not explicitly done → keep (conservative buffer)
        # P1-2 (codex focusjump-fix re-audit): only the CANONICAL workspace path is bundled for
        # quarantine. A stale / corrupted / polluted sidecar could point ``workspace`` at an
        # arbitrary existing file; ``_quarantine`` would then basename-fallback + ``shutil.move`` it
        # out of place (破坏面过大, 可逆≠可接受). Anything off the canonical
        # ``<home>/<project>/singlepane/<task>.handoff.code-workspace`` → WARN (no silent downgrade)
        # + quarantine the sidecar ONLY, never the foreign file.
        ws_raw = data.get("workspace") or ""
        expected_ws = queue_dir.parent / "singlepane" / f"{task}.handoff.code-workspace"
        ws_path = None
        if ws_raw:
            cand = Path(ws_raw)
            if cand == expected_ws and cand.is_file():
                ws_path = cand
            elif cand != expected_ws:
                # any off-canonical path (existing OR not) → WARN (codex re-audit polish: fully
                # honour 禁静默降级; a canonical-but-already-deleted ws stays quiet = normal cleanup).
                print(
                    f"[gc-singlepane] ⚠️ WARN {proj_name}/{task}: sidecar 'workspace' ({ws_raw}) is "
                    f"outside the canonical singlepane path ({expected_ws}); quarantining the "
                    "sidecar ONLY, NOT the foreign file.",
                    file=sys.stderr,
                )
        out.append(
            {
                "project": proj_name,
                "task": task,
                "reason": "done" if has_done else f"aged {age_days:.1f}d≥{retention_days}d, not-live",
                "sidecar": sp,
                "workspace": ws_path,
            }
        )
    return out


def _quarantine(
    root: Path, path: Path, stamp: str, *, ledger: _ledger.LedgerWrite | None = None
) -> Path:
    """Move ``path`` under ``<home>/_gc_quarantine/<stamp>/`` preserving its path relative to
    ``root`` (so a mistaken GC is restorable by reversing the move). Returns the new location.

    ``ledger`` (HF-v2 Phase 1b): only the caller knows whether ``path`` is the
    ``queue.singlepane`` sidecar (a censused kind) or its paired
    ``.handoff.code-workspace`` payload (census §1.2 exclusion) — passed ``None`` for
    the latter, exactly like ``ledger_unlink``'s call sites for that same exclusion."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = Path(path.name)
    dest = root / "_gc_quarantine" / stamp / rel
    _ledger.ledger_quarantine(path, dest, ledger=ledger)
    return dest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="handoff gc-singlepane",
        description="Quarantine STALE singlepane coordinator sidecars + workspace files so the "
        "shared identity resolver resolves uniquely again. dry-run by default; liveness-gated; "
        "reversible (quarantine, never unlink).",
    )
    ap.add_argument("--project", default=None, help="Limit to one project (default: all).")
    ap.add_argument(
        "--retention-days",
        type=float,
        default=_DEFAULT_RETENTION_DAYS,
        help="Conservative buffer: a not-done sidecar younger than this is kept (default 1.0). "
        "Liveness is the binding gate; this only guards probe blind spots for recent sidecars.",
    )
    ap.add_argument(
        "--protect",
        action="append",
        default=[],
        metavar="TASK",
        help="Task id to NEVER quarantine (repeatable). Belt-and-suspenders on top of the "
        "live-window gate (e.g. --protect sw-coord-p26).",
    )
    ap.add_argument(
        "--execute",
        action="store_true",
        help="Actually quarantine (move) the files (default: dry-run, moves nothing).",
    )
    args = ap.parse_args(argv)

    root = _config.home_dir()
    # Ledger gate config loaded DEFENSIVELY: the ledger is a shadow observer that must NEVER
    # affect/block the main flow (design core invariant). A config.json problem UNRELATED to the
    # ledger (e.g. a malformed ``baseline_hooks`` entry → ``KeyError`` in ``config.load``) must
    # degrade to "ledger off" here, not crash this safety-critical GC tool — which runs (default
    # dry-run) even when the ledger is disabled for the project. ``home_dir()`` above is the
    # byte-identical pre-1b main-path home resolver (bare env + expanduser, never raises).
    try:
        cfg = _config.load()
    except Exception:
        cfg = None
    live = _live_code_window_titles()
    if live is None:
        print(
            "[gc-singlepane] ⚠️ liveness probe UNAVAILABLE (no winlist binary / Quartz) — "
            "FAIL-SAFE: nothing is eligible (cannot prove any sidecar is dead).",
            file=sys.stderr,
        )
        if args.execute:
            print(
                "[gc-singlepane] --execute ABORTED: refusing to quarantine when liveness is "
                "unknown (a running coordinator could be wrongly cleaned).",
                file=sys.stderr,
            )
            return 1
    else:
        print(f"[gc-singlepane] liveness probe: {len(live)} VS Code window(s) across all Spaces.")

    candidates = find_gc_candidates(
        root,
        project=args.project,
        retention_days=args.retention_days,
        protect=set(args.protect),
        live_titles=live,
    )
    if not candidates:
        print("[gc-singlepane] nothing to GC — no stale, not-live supervisor sidecars.")
        return 0

    stamp = time.strftime("gc-%Y%m%dT%H%M%S", time.gmtime())
    moved = 0
    for rec in candidates:
        # Only the sidecar is the censused ``queue.singlepane`` kind (docs/ledger-writer-
        # census.md §1.2 excludes the paired ``.handoff.code-workspace`` payload from the
        # ledger entirely — it is an editor payload, not a protocol sidecar).
        files = [(rec["sidecar"], "queue.singlepane")] + (
            [(rec["workspace"], None)] if rec["workspace"] else []
        )
        for f, kind in files:
            verb = "quarantine" if args.execute else "would quarantine"
            print(f"  {verb} {rec['project']}/{rec['task']} ({rec['reason']}): {f}")
            if args.execute:
                ledger = _lref(cfg, rec["project"], rec["task"], kind) if kind else None
                _quarantine(root, f, stamp, ledger=ledger)
            moved += 1

    verb = "quarantined" if args.execute else "would quarantine"
    print(f"[gc-singlepane] {verb} {moved} file(s) across {len(candidates)} stale coordinator(s).")
    if args.execute:
        print(f"[gc-singlepane] moved under {root}/_gc_quarantine/{stamp}/ (reversible).")
    else:
        print("[gc-singlepane] dry-run — re-run with --execute to apply (review the list first).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
