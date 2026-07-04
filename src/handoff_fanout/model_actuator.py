"""Per-project model actuator — inject/clear the Claude Code ``model`` setting so a
spawned worker window runs on the difficulty-tier model the dispatcher chose (governance
rule ``model-difficulty-ladder``), and undo it at closeout WITHOUT clobbering an owner-set
model.

The ONLY viable injection point (spec ``spawn-model-actuator-spec.md`` §已验证事实):
the project's ``<workspace>/.claude/settings.local.json`` ``model`` field — a window that
opens on that workspace reads it and runs that model, overriding the global default. The
VS Code ``/open`` URI carries only ``session``+``prompt`` (no model), and there is no ``code
--model`` CLI or env seam, so the settings file is the one place that works.
``settings.local.json`` is project-gitignored fleet-wide, so writing it produces no git churn.

## Design under the two hard requirements

1. **Never clobber an owner-set model — even under concurrency / leaks.** Phase-0 found real
   projects (``erp-system``, a *worktree* project → concurrent same-project workers) whose
   ``settings.local.json`` already carries an owner-chosen ``model``. Two mechanisms keep it
   safe (dual-brain audit RED closed these; the naïve first cut lost the owner value):

   * **Marker with owner-baseline carry-forward.** ``inject_model`` records what it injected
     plus the value the key held *before* into a per-project **marker**
     (``$HANDOFF_HOME/<project>/model-actuator.json``). When it injects over a value that is
     ITSELF a still-in-effect prior injection (an existing marker whose ``injected`` equals the
     file's current model), it carries forward that marker's recorded owner baseline rather than
     capturing the prior injection as the "owner value" — so a second/concurrent same-project
     ``--model`` dispatch can never bake an intermediate actuator tier in as the baseline and
     permanently destroy the owner's model. ``clear_model`` acts ONLY when a marker exists AND
     the file's current model is still exactly what we injected; it then **restores** the owner's
     prior value (or removes the key iff we added it).

   * **Clear-before-every-dispatch (leak self-heal).** Dispatch is the caller's single funnel,
     but a worker's window is often closed by the autoclose reconciler / a crash WITHOUT a
     terminal ``dump``/``audit-discharge`` — so those closeout clears don't always fire and an
     injected tier can leak in ``settings.local.json``. ``spawn`` therefore runs ``clear_model``
     on EVERY dispatch (a no-``--model`` dispatch calls it directly; a ``--model`` dispatch's
     inject carries the baseline forward): the marker makes this a no-op for a project the
     actuator never injected into (an owner-set model with no marker is byte-untouched), and a
     leak from a prior un-cleared worker is cleaned here at the next dispatch. This is NOT the
     spec-rejected "restore-after-spawn" (which races the async window open) — it fires when a
     NEW task dispatches, long after the prior window read its model.

2. **Atomic, serialized, non-destructive writes.** ``inject_model`` merges ``model`` while
   preserving every other key (permissions / MCP config / …) via :func:`atomic.atomic_replace`
   (temp + ``os.replace``). A ``settings.local.json`` that EXISTS but is unparseable / not a JSON
   object is NOT overwritten — ``inject_model`` raises so the caller fail-closes rather than
   silently destroying the owner's (broken) local config. The marker+settings pair is written
   under a DEDICATED per-project actuator flock (:func:`_actuator_lock`) so two concurrent
   same-project ``--model`` dispatches can never interleave their two writes and tear the pair
   apart (which would strand the owner baseline) — the lock is separate from the dispatch's own
   spawn lock, so it never touches the spawn hot path. And a settings write that fails after the
   marker was overwritten rolls the PRIOR marker back, so a re-inject over an existing injection
   never loses its recorded owner baseline.

Accepted residuals (spec §限制, owner-acknowledged; dual-brain R2 reviewed — a model *preference*
in a local file, owner-recoverable, so these do not warrant a journal or a spawn-hot-path lock):
  * the model lives in a per-PROJECT file → "near per-task"; concurrent same-project dispatches of
    different tiers race to a single effective model (never a crash; the owner baseline is always
    preserved by the carry-forward + lock), and a manual owner open in the narrow window between an
    un-cleared worker close and the next dispatch inherits the leaked tier (self-heals next dispatch);
  * a ``clear_model`` WRITE that fails on a disk error leaves the injected tier in place (a leaked
    *tier*, not an owner-model loss) — best-effort, self-heals on the next dispatch's clear; the
    no-model clear is deliberately NOT fail-closed on this, because failing the common default-tier
    dispatch path on a cleanup hiccup is a worse trade than a self-healing tier leak.

Imported by ``spawn`` (inject + clear), ``dump`` + ``codex_audit`` (clear). Standalone module so
``spawn`` never imports ``dump`` (design §13 red line). NOTE the marker lives at the project root
under ``$HANDOFF_HOME`` (NOT queue/ack/batches) and is written with ``ledger=`` omitted, so it is
outside the 1a ledger writer census's scan scope — no census entry is required.
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path

from handoff_fanout import atomic
from handoff_fanout import config as _config

# A permissive model-id shape (never a hard whitelist — the ladder rule itself notes
# "未来模型版本变化", so a whitelist would reject a valid new model the day it ships).
# Allows the ``[1m]`` context suffix (e.g. ``claude-sonnet-5[1m]``) and plain aliases
# (``opus``). The value is written into JSON via ``json.dumps`` (no shell), so this is a
# sanity gate against gross garbage (empty / whitespace / control chars), not a security
# boundary. The dispatcher is responsible for passing a real ladder tier.
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,63}$")

_SETTINGS_REL = (".claude", "settings.local.json")
_MARKER_NAME = "model-actuator.json"


def is_valid_model(model: str) -> bool:
    """True iff ``model`` is a plausibly well-formed model id / alias."""
    return bool(_MODEL_RE.match(model))


def settings_path(workspace: Path) -> Path:
    """``<workspace>/.claude/settings.local.json`` — where Claude Code reads ``model``.

    For a worktree worker ``<workspace>/.claude`` is a symlink into the source repo's
    ``.claude`` (see ``worktree.link_files``), so writing the source ``workspace`` here and the
    worktree reading through the symlink resolve to the SAME file — both isolation modes
    converge on the source repo's ``settings.local.json``.
    """
    return workspace.joinpath(*_SETTINGS_REL)


def _marker_path(cfg: _config.Config, project: str) -> Path:
    return cfg.home / project / _MARKER_NAME


def _actuator_lock(cfg: _config.Config, project: str):
    """A DEDICATED per-project flock serializing the actuator's marker+settings read-modify-write
    as an atomic pair (dual-brain R2 codex #1). Kept SEPARATE from the dispatch's project spawn
    lock so it never touches the spawn hot path (gemini's concern) — it is held only around the
    brief file writes inside :func:`inject_model` / :func:`clear_model`. flock is kernel-released
    on process death (``atomic.acquire_dir_lock``), so a crashed holder never wedges it; short
    retries because the critical section is microseconds. Anchor is a top-level dotfile (outside
    queue/ack/batches → outside the ledger census scan)."""
    return atomic.acquire_dir_lock(
        cfg.home / project / ".model-actuator.lock", retries=6, wait_seconds=0.1
    )


def _load_json(path: Path) -> dict:
    """Best-effort read of a JSON object; missing/corrupt/non-object → ``{}`` (used for the
    marker, where a missing or unreadable marker legitimately means "nothing to undo")."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_settings_for_inject(path: Path) -> dict:
    """Load ``settings.local.json`` for a merge-inject.

    Missing → ``{}`` (create fresh). But a file that EXISTS yet is unparseable / not a JSON
    object is NOT clobbered — raise ``ValueError`` so the caller fail-closes the dispatch rather
    than silently destroying the owner's (broken) local config (dual-brain codex #3 / critic).
    An ``OSError`` (permission etc.) propagates for the same fail-closed treatment.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ValueError(
            f"{path} exists but is not valid JSON — refusing to overwrite owner config ({e})"
        ) from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object — refusing to overwrite owner config")
    return data


def _load_settings_for_clear(path: Path) -> tuple[str, dict]:
    """Load ``settings.local.json`` for a CLEAR, distinguishing three outcomes (dual-brain R3):
    ``("missing", {})`` — the file is genuinely gone (the injected model went with it → safe to
    consume the marker, nothing to restore); ``("unreadable", {})`` — a transient read error or a
    corrupt file (state UNKNOWN → the caller must NOT consume the marker, else the injected tier
    would be stranded with no marker to ever restore the owner baseline); ``("ok", data)`` — a
    readable JSON object. The blunt ``_load_json`` (which maps unreadable→``{}``) is unsafe for
    clear precisely because it cannot tell "no model" from "couldn't read the model"."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing", {}
    except OSError:
        return "unreadable", {}
    try:
        data = json.loads(raw)
    except ValueError:
        return "unreadable", {}
    if not isinstance(data, dict):
        return "unreadable", {}
    return "ok", data


def _write_json(path: Path, data: dict) -> None:
    atomic.atomic_replace(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def inject_model(cfg: _config.Config, project: str, workspace: Path, model: str) -> bool:
    """Merge ``model`` into ``<workspace>/.claude/settings.local.json`` and record a marker so
    :func:`clear_model` can later restore an owner-set model without clobbering it.

    Returns ``True`` if the settings file's ``model`` value changed. Raises ``ValueError`` on an
    invalid model string OR a present-but-corrupt settings file; propagates ``OSError`` on a hard
    write/read failure. The caller (``spawn``) treats ANY of these as fail-closed — never
    dispatching on the wrong model rather than silently downgrading a tier.

    Owner-baseline carry-forward: if the current settings model is itself a still-in-effect prior
    injection (an existing marker whose ``injected`` == the file's current model), the ``prev_*``
    recorded here is inherited from THAT marker (the true owner baseline) — so chained/concurrent
    same-project dispatches never capture an intermediate actuator tier as the baseline. Marker is
    written BEFORE the settings file (crash-safe: a settings write that then fails leaves a marker
    whose ``injected`` != the file's model, which :func:`clear_model` safely skips).
    """
    if not is_valid_model(model):
        raise ValueError(f"invalid model id: {model!r}")
    path = settings_path(workspace)
    marker_path = _marker_path(cfg, project)
    with _actuator_lock(cfg, project):  # serialize marker+settings as an atomic pair (R2 #1)
        data = _load_settings_for_inject(path)
        cur_model = data.get("model")
        existing = _load_json(marker_path)  # the prior marker (dict, or {} if missing/corrupt)
        if existing.get("injected") is not None and existing.get("injected") == cur_model:
            # current file model is still an actuator injection → its recorded prev IS the owner baseline
            prev_present = bool(existing.get("prev_present"))
            prev_model = existing.get("prev_model")
        else:
            prev_present = "model" in data
            prev_model = cur_model
        marker = {
            "injected": model,
            "prev_present": prev_present,
            "prev_model": prev_model,
            "settings_path": str(path),
        }
        _write_json(marker_path, marker)
        if cur_model == model:
            return False  # already the requested model — marker still recorded for a faithful clear
        data["model"] = model
        try:
            _write_json(path, data)
        except OSError:
            # Settings write failed AFTER the marker was overwritten. Restore the PRIOR marker so a
            # re-inject over an existing injection doesn't lose its recorded owner baseline (R2 #3);
            # a fresh inject (no valid prior marker) removes the marker we just added. Best-effort,
            # then re-raise so the caller (spawn) fail-closes the dispatch (no silent wrong tier).
            with contextlib.suppress(OSError):
                if existing:
                    _write_json(marker_path, existing)
                else:
                    marker_path.unlink()
            raise
        return True


def clear_model(cfg: _config.Config, project: str) -> bool:
    """Undo the actuator's injection for ``project`` (at closeout OR at the next dispatch).

    No-op (returns ``False``) unless a marker exists AND the settings file's current ``model`` is
    still exactly the value we injected. When it is:
      * the key existed before we injected → **restore** the owner's prior value;
      * we added the key → **remove** it (and delete the file if it is now empty).
    A present-but-CORRUPT marker (unreadable JSON) is unlinked so it stops making every later
    closeout a no-op (which would leak the injected tier) — the stale settings model self-heals on
    the next ``--model`` dispatch. The marker is always consumed. Idempotent — safe to call from
    every closeout/dispatch path; a second call finds no marker and no-ops.
    """
    marker_path = _marker_path(cfg, project)
    if not marker_path.exists():
        return False  # nothing was ever injected (fast path, no lock needed)
    try:
        with _actuator_lock(cfg, project):  # pair with inject's lock (R2 #1)
            return _clear_locked(cfg, project, marker_path)
    except atomic.LockAcquisitionError:
        # Another actuator op holds the lock (it will finish the marker+settings pair). Best-effort:
        # skip rather than fight — a missed clear leaks at most a tier (self-heals next dispatch),
        # never worth failing a closeout / blocking on contention.
        return False


def _clear_locked(cfg: _config.Config, project: str, marker_path: Path) -> bool:
    marker = _load_json(marker_path)
    if not marker:
        # present but corrupt/non-object → we can't know what to restore; drop it so future
        # closeouts stop no-op'ing (workflows P2). Don't touch settings (unknown injected value).
        with contextlib.suppress(OSError):
            marker_path.unlink()
        return False
    injected = marker.get("injected")
    path = Path(marker.get("settings_path") or settings_path(cfg.workspace_root / project))
    status, data = _load_settings_for_clear(path)
    if status == "unreadable":
        # settings state UNKNOWN (transient read error / corrupt) — do NOT consume the marker,
        # else the injected tier would be stranded with no marker to restore the owner baseline
        # (R3 codex). Leave both intact; a later clear (or the next dispatch) retries safely.
        return False
    acted = False
    if status == "ok" and injected is not None and data.get("model") == injected:
        if marker.get("prev_present"):
            data["model"] = marker.get("prev_model")  # restore owner's baseline
            _write_json(path, data)
        else:
            data.pop("model", None)  # we added it — take it back out (pop: never raises)
            if data:
                _write_json(path, data)
            else:
                with contextlib.suppress(OSError):
                    path.unlink()  # don't leave a bare "{}" local-settings file
        acted = True
    # Consume the marker ONLY when the state was determinable: status 'missing' (the injected
    # model went with the deleted file — nothing to restore) OR status 'ok' (we restored/removed,
    # or read the model successfully and it no longer matches = owner changed it since).
    with contextlib.suppress(OSError):
        marker_path.unlink()
    return acted
