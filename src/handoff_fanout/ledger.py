"""HF-v2 Phase 1a event ledger — additive shadow observer over sidecar writes.

C0 boundary (design ``audits/hf-v2-evolution-design.md`` v3.3 §3.1): the sidecar files
under ``queue/`` / ``ack/`` / ``batches/`` remain the single source of truth. This module
NEVER gates or blocks a write, and an append failure never propagates into the caller —
it is recorded to the spool (``ledger-state/``) instead. No rotation in 1a; no SOT flip.

Layout (``$HANDOFF_HOME/<project>/``):
  * ``ledger/events.jsonl``   — append-only, one JSON object per line, physical file
                                order IS the authoritative order (``ts`` is diagnostic
                                only — see :func:`replay`).
  * ``ledger-state/spool.jsonl``      — structured record of append failures.
  * ``ledger-state/spool_overflow``  — sticky marker: the spool hit its cap and dropped
                                        an unconfirmed entry. Only a future sweep (1b)
                                        clears it; :func:`verify` treats its presence as
                                        DEGRADED for every covered kind of this project.
  * ``ledger-state/epoch``   — a bare integer; bumped by a future sweep (1b). 1a always
                               reports epoch 0 (no sweep exists yet to bump it).

See ``docs/ledger-writer-census.md`` for the kind → writer-coverage table this module's
:data:`COVERED_KINDS` / :data:`UNVERIFIABLE_KINDS` mirror.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

SCHEMA_VERSION = 1

LEDGER_DIRNAME = "ledger"
LEDGER_FILENAME = "events.jsonl"
STATE_DIRNAME = "ledger-state"
SPOOL_FILENAME = "spool.jsonl"
OVERFLOW_MARKER = "spool_overflow"
EPOCH_FILENAME = "epoch"

# Bounded spool (design §3.1 "有界但不静默丢证据"): once the spool holds this many
# unconfirmed entries, further append-failures are dropped WITHOUT growing the file
# further, but the drop itself is never silent — it stamps the sticky overflow marker.
MAX_SPOOL_ENTRIES = 2000

OP_CREATE = "create"
OP_UPDATE = "update"
OP_DELETE = "delete"
OP_QUARANTINE = "quarantine"

STATE_OK = "OK"
STATE_DEGRADED = "DEGRADED"
STATE_UNVERIFIABLE = "UNVERIFIABLE"

# ─── census mirror (docs/ledger-writer-census.md §1.1) ──────────────────────────
#
# A kind absent from BOTH sets below is unknown to the 1a census — verify() treats it
# as UNVERIFIABLE with an "uncensused kind" note (fail-safe: never claim OK for a kind
# the census has not vetted), rather than silently ignoring it.

COVERED_KINDS: frozenset[str] = frozenset(
    {
        "ack.queued",
        "ack.singlepane_busy",
        "ack.old_ready",
        "batch.manifest",
        "batch.fanin_blocked",
        "batch.sub.done",
        "batch.sub.env",
        # 1b (docs/ledger-writer-census.md §1.1a/§1.1): these kinds' ONLY known uncovered
        # writer was a watchdog.py/worktree.py/gc_singlepane.py call site that never threaded
        # `cfg`/`ledger=` — now fixed (watchdog.py's `_lref` mirrors dump.py's; worktree.py's
        # GC reclaim and gc_singlepane.py's `_quarantine()` route through `ledger_unlink()` /
        # `ledger_quarantine()` respectively). Promoted from UNVERIFIABLE now that every
        # known possible writer for each is covered. (`queue.singlepane` was in this batch
        # but is AC-1-reset back to UNVERIFIABLE by 1b-2 fix1 — watchdog.py's mode-5
        # `_mark_stale_spawn` note teaches the operator a bare `rm` of it, see below.)
        "queue.md",
        "ack.worktree",
        "batch.corrupted",
        "batch.fanin_env",
        "batch.fanin_triggered",
        # 1b-2 (census "launcher 写点表"): these kinds' ONLY uncovered writer was
        # install/auto-continue.sh (bash) — write_ack's `>` overwrite for ack.submitted,
        # the queue.uri↔launched mv pair's launched side. The launcher now
        # appends committed-events through `handoff ledger append` by absolute path
        # (bounded + `|| true` fail-open at every call site; --source bash-launcher).
        # Their delete side was already covered (dump.py handle_cleanup_orphan via
        # ledger_unlink; launched's mv-back delete is instrumented too). Promoted from
        # UNVERIFIABLE now that every known possible writer for each is covered.
        # (`ack.spawned` was promoted alongside these but is demoted by 1b-2 fix1 — its
        # DELETE side has an out-of-band instruction-text writer, see below.)
        "ack.submitted",
        "launched",
        # 1b-3 (census "node 写点表"): the §6c reclaim sidecars the VS Code extension
        # writes. Writer closure per the target-closed scan (census §1.1e shapes
        # `.reclaim_ack.json` / `.host_pid.json`):
        #  * ack.reclaim_ack — create/update: extension.ts writeReclaimAck (sole write
        #    chokepoint, instrumented via `handoff ledger append --source
        #    vscode-extension`); delete: reclaim.py's two consume sites, routed through
        #    `ledger_unlink()` (1b-3). No instruction-text writers.
        #  * ack.host_pid — create/update: extension.ts writeHostPid (sole writer,
        #    instrumented the same way); never deleted (prune.py ACK_SIDECAR_EXTS
        #    deliberately excludes the §6c reclaim protocol files).
        "ack.reclaim_ack",
        "ack.host_pid",
    }
)

# kind -> human-readable uncovered-writer notes (surfaced verbatim in the verify report).
UNVERIFIABLE_KINDS: dict[str, list[str]] = {
    "queue.heartbeat": ["out-of-band: templates.py teaches the AI session a bare `touch`"],
    "batch.sub.heartbeat": ["out-of-band: templates.py teaches the AI session a bare `touch`"],
    # P1-alpha (fix3) — 1b closed the codex_audit.py python-uncovered writer (succession
    # relay now routes through ledger_write_text()); the two out-of-band instruction-text
    # writers below are prompt/brief text, not code, and stay unfixable in-scope.
    "queue.done": [
        "out-of-band: templates.py:338 teaches the AI session `touch {handoff_home}/{project}/queue/{task}.done`",
        "out-of-band: retro_gate.py:480 teaches the AI session `touch {queue_dir}/{task}.done` "
        "(the give-up path on a blocked retro gate)",
    ],
    # P1-beta (fix3): watchdog.py's own mode-4 recovery instructions (printed to a human/
    # AI operator, not a python call site) hand-write this kind — an out-of-band writer
    # the census's original code-only scan never surfaced.
    "batch.sub.blocked": [
        "out-of-band: watchdog.py:277 mode-4 (529-suspected) recovery instructions teach "
        "the operator/AI session `touch {batch_dir}/{sub_id}.blocked` (the give-up path "
        "that triggers degraded fan-in) — never routed through the facade",
    ],
    # Mixed ownership (design v3.3 §0/§1.2): python (dump.py/spawn.py/watchdog.py — 1b)
    # covers create/update/delete via the facade, and 1b-2 instrumented the launcher's
    # mv BOTH ways (dispatch claim + all 3 restore paths, see census "launcher 写点表").
    # The kind still cannot be promoted — TWO independent uncovered writers (1b-2 fix2
    # corrected the earlier "only prune.py left, hook it up and promote" claim, which
    # the target-closed instruction-text scan proved false):
    #  * prune.py's terminal-task cleanup bare-unlinks queue/<task>.uri (prune.py
    #    `f.unlink(missing_ok=True)`, SIDECAR_EXTS includes "uri") — python-uncovered
    #    delete writer, outside the 1b-2 slice's allowed-files scope;
    #  * watchdog.py:425 mode-6 (529-suspected) recovery manual teaches the operator/AI
    #    `touch <queue/task.uri>` (the re-spawn path) — an out-of-band CREATE-teach
    #    instruction-text writer no verb-based scan ever surfaced.
    # Either alone forces the WHOLE kind UNVERIFIABLE (AC-1; 禁凑 covered).
    "queue.uri": [
        "python-uncovered: prune.py terminal-task cleanup bare `.unlink(missing_ok=True)` "
        "(SIDECAR_EXTS includes 'uri') — never routed through ledger_unlink; 1b-2 scope "
        "excluded prune.py, left to a later slice",
        "out-of-band: watchdog.py:425 mode-6 (529-suspected) recovery manual teaches the "
        "operator/AI `touch <queue/task.uri>` (the re-spawn path) — create-side "
        "instruction-text writer (1b-2 fix2 target-closed scan)",
    ],
    # 1b closed watchdog.py's mode-5 write_with_fsync gap (now threads `ledger=`) and
    # retro_gate.py's bare open(...'a') gap (now routes through ledger_append_text()). The
    # templates.py out-of-band instruction text is prompt/brief text, not code — unfixable
    # in-scope, so this kind stays UNVERIFIABLE on those out-of-band writers (1b-2 fix1's
    # delete-side instruction-text scan added retro_gate.py's `rm` teaching — judgment
    # unchanged, the note is just complete now).
    "queue.BLOCKED.md": [
        "out-of-band: templates.py:165/:176/:482 teaches the AI session to hand-write "
        "queue/<task>.BLOCKED.md (echo instructions + a heredoc), never through the facade",
        "out-of-band: retro_gate.py:479 blocked-md ruling text teaches the owner/AI "
        "`rm <queue/task.BLOCKED.md>` (the resume path) — delete-side instruction text",
        "out-of-band: watchdog.py:426 mode-6 (529-suspected) recovery manual teaches the "
        "operator/AI `touch <queue/task.BLOCKED.md>` (the give-up path) — create-side "
        "instruction-text writer (1b-2 fix2 target-closed scan)",
    ],
    # 1b-2 fix1 (AC-1 demotions — delete-side instruction-text writers): watchdog.py's
    # live mode-5 `_mark_stale_spawn` writes a cleanup note whose instruction line
    # (watchdog.py:923, paths built at :909-:911) teaches the operator/AI
    # `rm <ack/task.spawned> <queue/task.singlepane> <marker>` — an out-of-band DELETE
    # writer for both kinds. Teaching-text deletes cannot be routed through any facade
    # (a free-hand `rm` is unobservable), so per AC-1 (any single uncovered possible
    # writer ⇒ the WHOLE kind is UNVERIFIABLE) both kinds are demoted:
    #  * ack.spawned — the 1b-2 create-side promotion (launcher CLI hookup) was an
    #    over-claim: the create side is instrumented, the delete side is not.
    #  * queue.singlepane — AC-1 reset of the 1b-1 promotion (the gc_singlepane facade
    #    fix stands; this is a DIFFERENT, delete-side out-of-band writer the create-side
    #    instruction-text scans never looked for).
    "ack.spawned": [
        "out-of-band: watchdog.py:923 `_mark_stale_spawn` (live mode-5) stale-residue "
        "note teaches the operator/AI `rm <ack/task.spawned>` — uncovered delete writer",
    ],
    "queue.singlepane": [
        "out-of-band: watchdog.py:923 `_mark_stale_spawn` (live mode-5) stale-residue "
        "note teaches the operator/AI `rm <queue/task.singlepane>` (same instruction "
        "line as ack.spawned) — uncovered delete writer; AC-1 reset of the 1b-1 promotion",
    ],
}

# kind -> (subdir, filename template). Drives both the real facade call sites' kind
# choice (informational) and verify()'s actual-filesystem scan.
_KIND_FILE: dict[str, tuple[str, str]] = {
    "queue.md": ("queue", "{task}.md"),
    "queue.uri": ("queue", "{task}.uri"),
    "queue.singlepane": ("queue", "{task}.singlepane"),
    "queue.done": ("queue", "{task}.done"),
    "queue.BLOCKED.md": ("queue", "{task}.BLOCKED.md"),
    "queue.heartbeat": ("queue", "{task}.heartbeat"),
    "ack.worktree": ("ack", "{task}.worktree"),
    "ack.queued": ("ack", "{task}.queued"),
    "ack.singlepane_busy": ("ack", "{task}.singlepane_busy.txt"),
    "ack.old_ready": ("ack", "{task}.old_ready"),
    "ack.spawned": ("ack", "{task}.spawned"),
    "ack.submitted": ("ack", "{task}.submitted"),
    # 1b-3: §6c reclaim sidecars (node extension write points — census "node 写点表").
    "ack.reclaim_ack": ("ack", "{task}.reclaim_ack.json"),
    "ack.host_pid": ("ack", "{task}.host_pid.json"),
}
# batch.* kinds live one level deeper (batches/<batch_id>/...) and are scanned specially
# by _scan_actual (a bare kind->template map can't express the extra path component).

# temp-path normalization rule (census §2): atomic_replace's handshake temp file must
# never be mistaken for a "real" (extra) file during a filesystem scan.
_ATOMIC_TMP_RE = re.compile(r"^\.(?P<name>.+)\.tmp\.\d+\.\d+$")

# launched/<task>-<ts>.txt ownership (1b-2 fix2 P1-α): the launcher names launched files
# `<task>-$(date +%s%N).txt` (auto-continue.sh dispatch claim — the timestamp is pure
# digits), so ownership is decided by EXACT reverse-parse: strip the trailing
# `-<digits>.txt` and require equality with the claiming task. NEVER a prefix glob —
# task ids in this repo chain fixes by suffix (`sw-a` / `sw-a-fix1`), so a `sw-a-*.txt`
# glob steals `sw-a-fix1`'s files: baseline() would mint a permanently-wrong attribution
# event (append-only — uncorrectable, and the idempotency skip makes re-runs keep it),
# and verify() would count the stolen file under the wrong task the same way. A launched
# entry that does not match the pattern at all belongs to no task (unclaimable — never
# scanned, never baselined).
_LAUNCHED_NAME_RE = re.compile(r"^(?P<task>.+)-(?P<ts>\d+)\.txt$")


# ─── writer-supplied event context ──────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class LedgerWrite:
    """Explicit, writer-supplied event context — never inferred by stack introspection
    (design: "writer 显式传参"). ``None`` anywhere a ``ledger=`` kwarg is accepted means
    "don't emit" (project not in ``ledger_shadow_projects``, or this kind is explicitly
    out of 1a scope per ``docs/ledger-writer-census.md`` §1.2)."""

    home: Path
    project: str
    task: str
    kind: str
    writer: str
    source: str = "python"


# ─── paths ───────────────────────────────────────────────────────────────────────


def ledger_path(home: Path, project: str) -> Path:
    return home / project / LEDGER_DIRNAME / LEDGER_FILENAME


def state_dir(home: Path, project: str) -> Path:
    return home / project / STATE_DIRNAME


def _spool_path(home: Path, project: str) -> Path:
    return state_dir(home, project) / SPOOL_FILENAME


def overflow_marker_path(home: Path, project: str) -> Path:
    return state_dir(home, project) / OVERFLOW_MARKER


def _epoch_path(home: Path, project: str) -> Path:
    return state_dir(home, project) / EPOCH_FILENAME


def _now_iso_us() -> str:
    # microsecond ISO timestamp — diagnostic only (design §3.1: never authoritative order).
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1e6) % 1_000_000:06d}Z"


# ─── content hashing / secret-scan ───────────────────────────────────────────────


def content_hash16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


_EMPTY_HASH = content_hash16(b"")

# dx-secret-scan-style regex gate (design §3.1: "append 入口挂 dx-secret-scan 同款正则闸").
# The event payload is already minimized (relpath + hash only — payload_ptr never carries
# file content), so this is defense-in-depth on the handful of caller-controlled STRING
# fields (kind / writer / delete_reason) — it never reads file content.
_SECRET_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"bearer\s+[a-z0-9._-]{10,}",
        r"authorization\s*[:=]\s*\S+",
        r"sk-[a-z0-9]{16,}",
        r"gh[oprsu]_[a-z0-9]{20,}",
        r"akia[0-9a-z]{12,}",
        r"\b[0-9a-f]{32,}\b",  # long hex blobs (session tokens / api keys)
    )
)


def _secret_scan_redact(*fields: str | None) -> bool:
    """True iff any field looks like a credential — caller drops/redacts it, never raises
    (the ledger is fail-open, but MUST NOT persist what it catches)."""
    return any(p.search(f) for f in fields if f for p in _SECRET_PATTERNS)


# ─── readiness probe (design §3.1 R3) ────────────────────────────────────────────


def ensure_spool_ready(home: Path, project: str) -> tuple[bool, str]:
    """Pre-create ``ledger-state/`` + a writable/capacity probe.

    Called when config-load determines ``project`` just entered
    ``ledger_shadow_projects`` — this is the ONLY place allowed to ``mkdir`` the state
    dir for the first time; the append-failure path (:func:`_spool_record`) must never
    do so (design §3.1: "append 失败路径禁止首次 mkdir spool"). Also exposed as the
    ``handoff ledger probe`` subcommand for a manual precheck.
    """
    d = state_dir(home, project)
    # PID-scoped name (not a fixed ``.probe``): two processes racing this probe at the
    # same moment (e.g. concurrent dump/spawn invocations right after the project enters
    # ledger_shadow_projects) must never collide on the same filename — one process's
    # `.unlink()` racing another's `.write_text()` on a SHARED name could make either
    # side see a spurious ENOENT/short-lived-file and fail-closed for no real reason.
    probe = d / f".probe.{os.getpid()}"
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
    except OSError as e:
        return False, f"ledger-state not writable: {e}"
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()
    return True, "ok"


# Per-process memoization: the design places the probe at "config-load determines the
# project just entered ledger_shadow_projects" — a one-time-per-enablement check, NOT a
# re-verify-on-every-sidecar-write cost. A short-lived CLI process (dump/spawn) calls
# this at most once per (home, project) even though it may emit a dozen ledgered events
# in one invocation. Cleared only by test fixtures (module-private, not part of the API).
_READY_CACHE: dict[tuple[str, str], bool] = {}


def is_spool_ready_cached(home: Path, project: str) -> bool:
    """Fail-closed gate consulted by every writer's ``_lref`` helper: probe failure MUST
    disable the double-write for the rest of this process (design §3.1: "probe 失败→
    fail-closed 关双写+WARN"), not just for the one call site that happened to trigger it."""
    key = (str(home), project)
    cached = _READY_CACHE.get(key)
    if cached is not None:
        return cached
    ok, reason = ensure_spool_ready(home, project)
    if not ok:
        print(
            f"⚠️  [ledger] {project}: readiness probe failed ({reason}) — shadow ledger "
            "double-write disabled for this process (fail-closed, primary flow unaffected).",
            file=sys.stderr,
        )
    _READY_CACHE[key] = ok
    return ok


# ─── append (the single O_APPEND write, design §3.1) ─────────────────────────────


def _seal_short_write(fd: int) -> str:
    """Best-effort damage control for a short ``os.write`` to the ``O_APPEND`` ledger fd
    (P1-D: an un-truncated partial line would sit at the tail with no trailing newline,
    so the NEXT successful append glues onto it — one unparseable line instead of two
    good ones being separated by a corrupt one).

    P1-gamma (fix3): this used to try ``ftruncate`` back to ``current_size - written``
    first. That reasoning silently assumed the bytes between our short write and the
    ``fstat()`` call were still ours. They are not, under real concurrency: dump/spawn/
    watchdog all open the SAME ``events.jsonl`` with ``O_APPEND`` and may complete their
    own (fully-formed, already-committed) append in that exact window. ``fstat()`` then
    reports a size that includes THEIR bytes too, and ``ftruncate(fd, current_size -
    written)`` chops the last ``written`` bytes off the file — which, at that point, are
    the tail of THEIR line, not ours. That truncates (partially or wholly) an event
    another process already committed, with no trace it ever happened. A pre-write
    ``fstat`` snapshot would be equally racy (stale the instant a concurrent appender
    lands between the snapshot and the truncate), so there is no safe offset to compute
    ftruncate against — the fix is to never call it.

    So the ONLY repair attempted now is sealing with a trailing newline: the partial
    (still corrupt) line at least stops accepting more bytes and can never glue onto
    whatever the NEXT successful append writes. This can still leave an already-landed
    concurrent line glued onto the tail of our own partial bytes with no leading
    separator (unavoidable once our short write is already on disk — we cannot insert a
    newline before bytes we already wrote) — that merged span shows up as ONE corrupt,
    unparseable line rather than being silently destroyed; ``replay()``'s
    ``corrupt_lines`` count (see below) is the honest channel that surfaces it as
    DEGRADED instead of a false OK. If even the seal write fails, the caller's spool
    record is tagged ``partial_bytes_left`` so an operator / verify consumer knows raw,
    unsealed partial bytes remain in ``events.jsonl``.

    Returns a short tag folded into the spool's ``err`` field by the caller.
    """
    try:
        os.write(fd, b"\n")
        return "sealed-with-newline"
    except OSError:
        return "partial_bytes_left"


def _append_line(home: Path, project: str, line: bytes, *, task: str, relpath: str) -> None:
    """Single bounded ``os.write`` to an ``O_APPEND`` fd. On ANY failure, falls back to
    the structured spool — never raises into the caller (fail-open, but auditable)."""
    path = ledger_path(home, project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
        try:
            written = os.write(fd, line)
            if written != len(line):
                outcome = _seal_short_write(fd)
                raise OSError(f"short write to {path}: {written}/{len(line)} bytes ({outcome})")
        finally:
            os.close(fd)
    except OSError as e:
        _spool_record(home, project, task=task, relpath=relpath, err=str(e))
        print(
            f"⚠️  [ledger] {project}: append failed for {task} ({e}) — spooled, "
            "primary flow unaffected.",
            file=sys.stderr,
        )


def _count_lines(path: Path) -> int:
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def _mark_overflow(home: Path, project: str) -> None:
    marker = overflow_marker_path(home, project)
    with contextlib.suppress(OSError):
        # The spool write that triggered this already proved ledger-state/ exists and is
        # writable — this is NOT the "first mkdir on an append-failure path" case the
        # design forbids (mkdir here is a harmless exist_ok no-op after a successful
        # spool write, not conjured up to paper over a missing probe).
        marker.parent.mkdir(parents=True, exist_ok=True)
        if not marker.exists():
            marker.write_text(_now_iso_us() + "\n", encoding="utf-8")


def _spool_record(home: Path, project: str, *, task: str | None, relpath: str | None, err: str) -> None:
    """Record an append failure. NEVER raises, NEVER ``mkdir``s ``ledger-state/`` for the
    first time (design §3.1) — if the dir is missing here, the readiness probe was
    skipped/failed and papering over that with an ad-hoc mkdir would hide the real bug.
    Bounded (:data:`MAX_SPOOL_ENTRIES`): once at cap, further entries are dropped and the
    sticky overflow marker is stamped instead of growing the spool file unboundedly."""
    path = _spool_path(home, project)
    try:
        if path.exists() and _count_lines(path) >= MAX_SPOOL_ENTRIES:
            _mark_overflow(home, project)
            return
        entry = {"ts": _now_iso_us(), "task": task, "relpath": relpath, "err": err}
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)  # no mkdir
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass  # the audit channel is fail-open; there is nothing more we can do


def _relpath(home: Path, path: Path) -> str:
    try:
        return str(path.relative_to(home))
    except ValueError:
        return str(path)


def record(
    ref: LedgerWrite | None,
    path: Path,
    *,
    op: str,
    content_hash: str | None,
    delete_reason: str | None = None,
) -> None:
    """Emit one committed-event (design §3.1: "sidecar 写成功后才 append" — callers invoke
    this ONLY after their own write/unlink has already succeeded). ``ref is None`` is the
    universal no-op (feature off for this project, or this kind is explicitly out of 1a
    scope) — every facade in this module and the ``atomic.py`` chokepoints funnel through
    here so that single check lives in exactly one place.

    The whole body below (event construction, not just the final ``os.write``) is wrapped
    in a fail-open boundary: this is an AUDIT channel bolted onto the primary write path
    (design §3.1's "append 任何异常绝不阻断主流程"), so ANY exception here — not just the
    ``OSError`` the append itself can raise — must degrade to the spool, never propagate
    into the caller's real write. A caller-supplied field that turns out to not be
    JSON-serializable (``json.dumps`` raising ``TypeError``) is the concrete case this
    guards against."""
    if ref is None:
        return
    try:
        # Secret-scan hit ⇒ downgrade the WHOLE event to "relpath + hash only" (design
        # §3.1: "命中拒记 payload") rather than redacting just the one matched field —
        # redacting only e.g. ``delete_reason`` while leaving a credential-shaped
        # ``kind``/``writer`` untouched would still persist the secret in plaintext.
        if _secret_scan_redact(ref.kind, ref.writer, delete_reason):
            kind = "[redacted:secret-scan]"
            writer = "[redacted:secret-scan]"
            if delete_reason is not None:
                delete_reason = "[redacted:secret-scan]"
        else:
            kind = ref.kind
            writer = ref.writer
        relpath = _relpath(ref.home, path)
        event = {
            "schema": SCHEMA_VERSION,
            "event_id": str(uuid.uuid4()),
            "ts": _now_iso_us(),
            "task": ref.task,
            "kind": kind,
            "op": op,
            "sidecar_relpath": relpath,
            "content_hash": content_hash,
            "payload_ptr": relpath,
            "writer": writer,
            "pid": os.getpid(),
            "source": ref.source,
        }
        if delete_reason is not None:
            event["delete_reason"] = delete_reason
        line = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    except Exception as e:  # the audit channel must never take the primary flow down with it
        _spool_record(ref.home, ref.project, task=ref.task, relpath=_relpath(ref.home, path), err=f"event construction failed: {e!r}")
        print(
            f"⚠️  [ledger] {ref.project}: event construction failed for {ref.task} ({e!r}) — "
            "spooled, primary flow unaffected.",
            file=sys.stderr,
        )
        return
    _append_line(ref.home, ref.project, line, task=ref.task, relpath=relpath)


# ─── delete/touch/write_text facades (design §3.1: no unlink/rename facade existed) ──


def _pre_unlink_snapshot(path: Path) -> tuple[str | None, str | None]:
    """``(content_hash16, delete_reason)`` captured BEFORE the unlink — content is gone
    after. Readable -> hash; unreadable/vanished -> ``(None, reason)`` (design §3.1 line
    66's tombstone hash rule)."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, f"unreadable:{type(e).__name__}"
    return content_hash16(data), None


def ledger_unlink(path: Path, *, missing_ok: bool = True, ledger: LedgerWrite | None = None) -> None:
    """``Path.unlink()`` + a delete tombstone. Only emits when the unlink ACTUALLY removed
    something (design's "committed-event" principle extended to deletes: record facts,
    not no-op cleanup attempts) — the common ``missing_ok=True`` idempotent-cleanup call
    against an already-absent file emits nothing.

    ``ledger=None`` (feature off for this project, or a call site that migrated to this
    facade for uniformity but deliberately opts the KIND out of 1a scope — e.g.
    ``*.handoff.code-workspace``, see ``docs/ledger-writer-census.md`` §1.2) must be a
    byte-identical no-op vs. the raw ``path.unlink(missing_ok=...)`` it replaced: no pre-
    unlink content read, since that read exists ONLY to compute a tombstone hash nobody
    will ever consume."""
    if ledger is None:
        try:
            path.unlink()
        except FileNotFoundError:
            if not missing_ok:
                raise
        return
    pre_hash, unreadable_reason = _pre_unlink_snapshot(path)
    try:
        path.unlink()
        existed = True
    except FileNotFoundError:
        existed = False
        if not missing_ok:
            raise
    if existed:
        record(ledger, path, op=OP_DELETE, content_hash=pre_hash, delete_reason=unreadable_reason)


def ledger_touch(path: Path, *, ledger: LedgerWrite | None = None) -> None:
    """``Path.touch()`` + a create event (empty-content hash, matching ``atomic_create``).

    Deliberately does NOT ``mkdir`` the parent — every migrated call site already had the
    parent directory guaranteed to exist (either created earlier in the same call, or by
    an explicit ``mkdir`` right before this call); the raw ``.touch()`` it replaced never
    created a missing parent either, and this facade must not silently change that."""
    path.touch()
    record(ledger, path, op=OP_CREATE, content_hash=_EMPTY_HASH)


def ledger_write_text(
    path: Path, content: str, *, encoding: str = "utf-8", ledger: LedgerWrite | None = None
) -> None:
    """``Path.write_text()`` + an update event. Deliberately NOT ``atomic.write_with_fsync``
    — this preserves each call site's EXISTING (non-atomic) write semantics; only ledger
    visibility is added (surgical: no unrelated behavior/durability change). Also does NOT
    ``mkdir`` the parent, for the same reason as :func:`ledger_touch` — every migrated call
    site already guarantees the parent exists (its own explicit ``mkdir`` or an earlier
    write into the same directory); the raw ``.write_text()`` it replaced never did either."""
    data = content.encode(encoding)
    path.write_text(content, encoding=encoding)
    record(ledger, path, op=OP_UPDATE, content_hash=content_hash16(data))


def ledger_append_text(
    path: Path, content: str, *, encoding: str = "utf-8", ledger: LedgerWrite | None = None
) -> None:
    """``open(path, "a").write()`` + an update event (1b: no append facade existed before —
    ``ledger_write_text`` is overwrite semantics, wrong for retro_gate.py's idempotent
    multi-block BLOCKED.md). Uses ``OP_UPDATE`` (not ``OP_CREATE``): an append targets a
    file that may already exist, so it is semantically closer to update. The content hash
    is computed on the FULL file AFTER the append (not just the appended chunk) — verify's
    per-relpath comparison keys on the file's current content identity, not on any single
    write's delta. ``ledger=None`` is a byte-identical no-op vs. the raw ``open(...,
    "a").write()`` it replaced: no post-append re-read (that read exists only to compute a
    hash nobody will consume)."""
    with open(path, "a", encoding=encoding) as fh:
        fh.write(content)
    if ledger is None:
        return
    try:
        full_hash = content_hash16(path.read_bytes())
    except OSError:
        full_hash = None
    record(ledger, path, op=OP_UPDATE, content_hash=full_hash)


def ledger_quarantine(src: Path, dst: Path, *, ledger: LedgerWrite | None = None) -> None:
    """``shutil.move(src, dst)`` + an ``op=quarantine`` tombstone (1b: no quarantine facade
    existed before — ``gc_singlepane.py``'s ``_quarantine()`` moves a live sidecar out from
    under its kind's relpath without deleting it, which ``ledger_unlink`` cannot express).
    Mirrors :func:`ledger_unlink`'s "snapshot content BEFORE the operation erases it from
    this relpath" ordering — the tombstone's ``content_hash`` is the pre-move hash (or
    ``None`` + a ``delete_reason`` if unreadable), matching the tombstone-hash rule
    (design §3.1) even though quarantine does not destroy the bytes, only their relpath.
    ``ledger=None`` is a byte-identical no-op vs. the raw ``shutil.move()`` it replaced: no
    pre-move content read."""
    if ledger is None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return
    pre_hash, unreadable_reason = _pre_unlink_snapshot(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    record(ledger, src, op=OP_QUARANTINE, content_hash=pre_hash, delete_reason=unreadable_reason)


# ─── replay ──────────────────────────────────────────────────────────────────────


def replay(home: Path, project: str) -> tuple[dict[str, dict], bool, int]:
    """Fold ``ledger/events.jsonl`` into ``{relpath: last_state}`` by PHYSICAL FILE ORDER
    (``ts`` is diagnostic only — design §3.1). Returns ``(state, torn_tail, corrupt_lines)``:

    * ``torn_tail`` — the FINAL line was unparseable. Tolerated as the expected shape of a
      crash mid-``os.write`` (truncates only the file's tail, never an earlier line,
      because every append is one bounded single ``os.write`` — design §3.1's short-write
      argument): the file is still trustworthy for every line before it.
    * ``corrupt_lines`` — P1-D: total count of unparseable lines at ANY position (this
      INCLUDES a torn tail, so ``torn_tail is True`` implies ``corrupt_lines >= 1``, never
      the other way only). A corrupt line that is NOT the tail is real, unexplained
      corruption sitting between two otherwise-good lines — previously this was
      "defensively skipped" with no signal at all, letting the neighboring good event's
      verify report a false OK. replay() itself never raises on either case; the caller
      (:func:`verify`) is the one that turns a nonzero ``corrupt_lines`` into DEGRADED."""
    path = ledger_path(home, project)
    state: dict[str, dict] = {}
    if not path.exists():
        return state, False, 0
    raw = path.read_bytes()
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines = lines[:-1]  # the expected trailing newline
    torn_tail = False
    corrupt_lines = 0
    last_idx = len(lines) - 1
    for i, raw_line in enumerate(lines):
        if not raw_line.strip():
            continue
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            corrupt_lines += 1
            if i == last_idx:
                torn_tail = True
            continue
        relpath = event.get("sidecar_relpath")
        if not relpath:
            continue
        op = event.get("op")
        state[relpath] = {
            "task": event.get("task"),
            "kind": event.get("kind"),
            "op": op,
            "content_hash": event.get("content_hash"),
            "delete_reason": event.get("delete_reason"),
            "exists": op not in (OP_DELETE, OP_QUARANTINE),
            "source": event.get("source"),
        }
    return state, torn_tail, corrupt_lines


def tail(home: Path, project: str, n: int = 20) -> list[dict]:
    """The last ``n`` raw events (newest last), tolerating a torn final line."""
    path = ledger_path(home, project)
    if not path.exists():
        return []
    out: list[dict] = []
    for raw_line in path.read_bytes().split(b"\n"):
        if not raw_line.strip():
            continue
        with contextlib.suppress(json.JSONDecodeError):
            out.append(json.loads(raw_line))
    return out[-n:]


# ─── actual-filesystem scan (verify's "actual" side) ─────────────────────────────


def _is_transient_tmp(name: str) -> bool:
    """Census §2 temp-path normalization: ``atomic_replace``'s handshake temp file must
    never be counted as an "extra" file during a real scan."""
    return bool(_ATOMIC_TMP_RE.match(name))


def _hash_file(path: Path) -> str | None:
    try:
        return content_hash16(path.read_bytes())
    except OSError:
        return None


def _scan_actual(home: Path, project: str, task: str) -> dict[str, tuple[str, str | None]]:
    """``{relpath: (kind, content_hash_or_None_if_unreadable)}`` for every on-disk file
    the census (``_KIND_FILE`` + the batch.* kinds) says COULD belong to ``task`` — only
    existing files are included (a kind whose file is absent contributes nothing here;
    :func:`verify` treats that as "ledger must also say deleted/never-created")."""
    root = home / project
    actual: dict[str, tuple[str, str | None]] = {}

    def _consider(kind: str, path: Path) -> None:
        if _is_transient_tmp(path.name):
            return
        if path.exists() and path.is_file():
            actual[_relpath(home, path)] = (kind, _hash_file(path))

    for kind, (subdir, template) in _KIND_FILE.items():
        _consider(kind, root / subdir / template.format(task=task))

    # batch.* kinds: `task` may itself be a batch_id (manifest / fanin_blocked / fanin_env /
    # corrupted / fanin_triggered) or a sub-task id nested one level under some batch_id we
    # don't know a priori.
    _consider("batch.manifest", root / "batches" / task / "manifest.json")
    _consider("batch.fanin_blocked", root / "batches" / task / "_fanin_blocked")
    _consider("batch.fanin_env", root / "batches" / task / "fan-in.env")
    _consider("batch.corrupted", root / "batches" / task / "_corrupted")
    _consider("batch.fanin_triggered", root / "batches" / task / "_fanin_triggered")
    batches_dir = root / "batches"
    if batches_dir.is_dir():
        for batch_dir in batches_dir.iterdir():
            if not batch_dir.is_dir():
                continue
            _consider("batch.sub.done", batch_dir / f"{task}.done")
            _consider("batch.sub.blocked", batch_dir / f"{task}.blocked")
            _consider("batch.sub.heartbeat", batch_dir / f"{task}.heartbeat")
            _consider("batch.sub.env", batch_dir / f"{task}.env")

    launched_dir = root / "launched"
    if launched_dir.is_dir():
        # P1-α: exact reverse-parse ownership (see _LAUNCHED_NAME_RE) — a prefix glob
        # here let `sw-a` claim `sw-a-fix1`'s files (live collision: sw-coord-p40 vs
        # sw-coord-p40-e2e), poisoning both verify and baseline attribution.
        for p in launched_dir.iterdir():
            m = _LAUNCHED_NAME_RE.match(p.name)
            if m is not None and m.group("task") == task:
                _consider("launched", p)

    return actual


# ─── verify ──────────────────────────────────────────────────────────────────────


def _events_by_source_for_task(home: Path, project: str, task: str) -> dict[str, int]:
    """RAW per-source event counts for ``task`` — every parseable line, superseded events
    included (P2-7 fix1: ``manual_events`` folds to last-event-per-relpath, which hides a
    forged event the moment a later facade write lands on the same relpath; the full
    minting surface needs the raw lines). Unparseable lines are skipped here — they are
    already surfaced by ``corrupt_lines``/``torn_tail``, not this diagnostic counter."""
    path = ledger_path(home, project)
    counts: dict[str, int] = {}
    if not path.exists():
        return counts
    for raw_line in path.read_bytes().split(b"\n"):
        if not raw_line.strip():
            continue
        with contextlib.suppress(json.JSONDecodeError):
            event = json.loads(raw_line)
            if event.get("task") == task:
                source = event.get("source") or "unknown"
                counts[source] = counts.get(source, 0) + 1
    return counts


def verify(home: Path, project: str, task: str) -> dict:
    """Per-file-kind × covered-op three-state report for ``task`` (design AC-1).

    Returns a dict shaped::

        {
          "project": ..., "task": ..., "epoch": <int>,
          "torn_tail": bool, "corrupt_lines": <int, project-wide, includes a torn tail>,
          "spool_entries": <int for this task>,
          "spool_overflow": bool,
          "manual_events": <int — relpaths whose LAST folded event has source "cli-manual"
                            (NOT a raw `handoff ledger append` invocation count: a manual
                            event later superseded by a facade write is not counted here).
                            Informational only, never changes the state below (P2-7);
                            kept for report-shape compat — the complete minting surface
                            is events_by_source>,
          "events_by_source": {<source>: <RAW event-line count for this task — every
                            line, superseded ones included; "python"/"bash-launcher"/
                            "cli-manual"/"baseline-snapshot"/... so a reviewer sees the
                            full CLI-forged surface, not just last-write survivors>},
          "kinds": {
            "<kind>": {
              "state": "OK"|"DEGRADED"|"UNVERIFIABLE",
              "uncovered_writers": [...],   # only for UNVERIFIABLE
              "extra": [...], "missing": [...], "content_mismatch": [...],
            }, ...
          }
        }
    """
    ledger_state, torn_tail, corrupt_lines = replay(home, project)
    ledger_for_task = {rp: e for rp, e in ledger_state.items() if e.get("task") == task}
    actual = _scan_actual(home, project, task)

    spool_entries_for_task = 0
    spool_path = _spool_path(home, project)
    if spool_path.exists():
        with contextlib.suppress(OSError):
            for raw_line in spool_path.read_bytes().split(b"\n"):
                if not raw_line.strip():
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    if json.loads(raw_line).get("task") == task:
                        spool_entries_for_task += 1
    overflow = overflow_marker_path(home, project).exists()

    # Visibility only (P2-7: `handoff ledger append` is a deliberate operator action,
    # gated the same as the automatic double-write; its ``--source`` is a closed
    # whitelist defaulting to "cli-manual" — the 1b-2 launcher's machine writes pass
    # "bash-launcher" and are deliberately NOT counted here). Counted so a reviewer can
    # SEE that a task's ledger state includes hand-forged events; it does NOT change the
    # OK/DEGRADED/UNVERIFIABLE determination below (those still fold every event, manual
    # or not, the same way — a manual append remains fully auditable on-disk history).
    # NOTE this folds first (last-event-per-relpath), so a superseded manual event is
    # invisible here — events_by_source below is the complete (raw-line) minting surface.
    manual_events = sum(1 for e in ledger_for_task.values() if e.get("source") == "cli-manual")
    events_by_source = _events_by_source_for_task(home, project, task)

    kinds_seen = {e["kind"] for e in ledger_for_task.values() if e.get("kind")}
    kinds_seen |= {k for k, _ in actual.values()}
    kinds_seen |= set(_KIND_FILE.keys())  # always report the full covered census, even absent

    report_kinds: dict[str, dict] = {}
    for kind in sorted(kinds_seen):
        if kind in UNVERIFIABLE_KINDS:
            report_kinds[kind] = {
                "state": STATE_UNVERIFIABLE,
                "uncovered_writers": UNVERIFIABLE_KINDS[kind],
                "extra": [],
                "missing": [],
                "content_mismatch": [],
            }
            continue
        if kind not in COVERED_KINDS:
            report_kinds[kind] = {
                "state": STATE_UNVERIFIABLE,
                "uncovered_writers": ["uncensused kind — not in docs/ledger-writer-census.md"],
                "extra": [],
                "missing": [],
                "content_mismatch": [],
            }
            continue

        relpaths = {rp for rp, e in ledger_for_task.items() if e.get("kind") == kind}
        relpaths |= {rp for rp, (k, _) in actual.items() if k == kind}
        extra, missing, mismatch = [], [], []
        for rp in sorted(relpaths):
            ledger_entry = ledger_for_task.get(rp)
            actual_hash = actual.get(rp, (None, None))[1]
            actual_exists = rp in actual
            ledger_says_exists = bool(ledger_entry and ledger_entry.get("exists"))
            if actual_exists and not ledger_says_exists:
                extra.append(rp)
            elif ledger_says_exists and not actual_exists:
                missing.append(rp)
            elif (
                ledger_says_exists
                and actual_exists
                and ledger_entry is not None
                and ledger_entry.get("content_hash") is not None
                and ledger_entry.get("content_hash") != actual_hash
            ):
                mismatch.append(rp)
        clean = not (extra or missing or mismatch)
        # P1-D: any unparseable line anywhere in this project's events.jsonl (not just a
        # torn TAIL) taints every kind's verify for this project — `corrupt_lines` already
        # counts a torn tail too, so `torn_tail` is a strict subset; kept explicit below
        # for readability/self-documentation, not because it adds a case corrupt_lines
        # doesn't already cover.
        degraded_signal = spool_entries_for_task > 0 or torn_tail or overflow or corrupt_lines > 0
        if clean and not degraded_signal:
            state = STATE_OK
        else:
            state = STATE_DEGRADED
        report_kinds[kind] = {
            "state": state,
            "uncovered_writers": [],
            "extra": extra,
            "missing": missing,
            "content_mismatch": mismatch,
        }

    return {
        "project": project,
        "task": task,
        "epoch": _read_epoch(home, project),
        "torn_tail": torn_tail,
        "corrupt_lines": corrupt_lines,
        "spool_entries": spool_entries_for_task,
        "spool_overflow": overflow,
        "manual_events": manual_events,
        "events_by_source": events_by_source,
        "kinds": report_kinds,
    }


def _read_epoch(home: Path, project: str) -> int:
    """1a never bumps this (no sweep exists yet — design §3.1's epoch/归零 is a 1b
    consumer of this file); reading it now just future-proofs the report shape + lets
    the DoD's "verify output carries an epoch id" assertion hold from day one."""
    path = _epoch_path(home, project)
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


# ─── multi-task verify (1b: `handoff ledger verify --all`) ───────────────────────
#
# Longest-suffix-first so e.g. ".BLOCKED.md" is matched before the shorter ".md" would
# wrongly claim it, and "ack.singlepane_busy.txt" before a hypothetical bare ".txt".

_QUEUE_TASK_SUFFIXES = (".BLOCKED.md", ".md", ".uri", ".singlepane", ".done", ".heartbeat")
# Cross-project INBOX delivery (e.g. dharmaxis 中枢 directly writes queue/INBOX-from-*.md:
# a cross-project message inbox, NOT a handoff task — no .uri, not produced by any handoff
# write path → the ledger has no create event for it). Such a file happens to land in queue/ and
# match the {task}.md shape, but it is NOT a task sidecar — it must not be reverse-parsed
# into a task, or verify treats it as some task's queue.md → permanent unexplained `extra`
# → DEGRADED, poisoning the sweep alarm channel (C0). Prefix tuple; add a new external
# delivery prefix here if the cross-project inbox convention grows one.
_EXTERNAL_DELIVERY_PREFIXES = ("INBOX-",)
_ACK_TASK_SUFFIXES = (
    ".reclaim_ack.json",  # 1b-3: §6c node-written sidecars (longest first, no overlap)
    ".host_pid.json",
    ".singlepane_busy.txt",
    ".worktree",
    ".queued",
    ".old_ready",
    ".spawned",
    ".submitted",
)
_BATCH_SUB_TASK_SUFFIXES = (".done", ".blocked", ".heartbeat", ".env")
# batch-dir entries that are NOT a sub-task id's sidecar (design §1.1a "not a kind" list +
# dump.py's own SPECIAL_MARKERS, which all start with "_") — excluded so e.g. "fan-in.env"
# never gets misread as a sub-task literally named "fan-in".
_BATCH_LEVEL_NAMES = frozenset({"manifest.json", "fan-in.env"})


def _enumerate_tasks(home: Path, project: str) -> set[str]:
    """Reverse on-disk sidecar filenames under ``queue/`` + ``ack/`` + ``batches/*/`` +
    ``launched/`` into a task-id set: "every task that still has a breadcrumb on disk
    RIGHT NOW" (design §3.1's "--all"/多任务扫描来源). Deliberately does NOT replay the
    whole ledger to reconstruct historical task ids — a long-GC'd task's stale ledger
    entries would resurrect it here and manufacture spurious ``missing`` reports for
    sidecars that were legitimately cleaned up (docs/ledger-writer-census.md §6 DoD:
    "不要尝试 replay 整个账本反推所有历史 task"). A batch directory's own name is
    included as a task id too (the ``batch.*`` kinds key their events on the batch id,
    not a sub-task id). The ``launched/`` side (P1-α) uses the same EXACT reverse-parse
    as ``_scan_actual`` (``_LAUNCHED_NAME_RE`` — never a prefix/suffix heuristic), so an
    orphan launched file whose task has no other breadcrumb still gets its own task
    entry (verify --all covers it; baseline can backfill it) instead of being silently
    claimable by a shorter-named task."""
    root = home / project
    tasks: set[str] = set()

    queue_dir = root / "queue"
    if queue_dir.is_dir():
        for p in queue_dir.iterdir():
            if not p.is_file() or _is_transient_tmp(p.name):
                continue
            # External cross-project deliveries (INBOX-*) are not task sidecars — skip
            # before the suffix match so they never manufacture a phantom task (C0).
            if p.name.startswith(_EXTERNAL_DELIVERY_PREFIXES):
                continue
            for suffix in _QUEUE_TASK_SUFFIXES:
                if p.name.endswith(suffix):
                    tasks.add(p.name[: -len(suffix)])
                    break

    ack_dir = root / "ack"
    if ack_dir.is_dir():
        for p in ack_dir.iterdir():
            if not p.is_file() or _is_transient_tmp(p.name):
                continue
            for suffix in _ACK_TASK_SUFFIXES:
                if p.name.endswith(suffix):
                    tasks.add(p.name[: -len(suffix)])
                    break

    batches_dir = root / "batches"
    if batches_dir.is_dir():
        for batch_dir in batches_dir.iterdir():
            if not batch_dir.is_dir():
                continue
            tasks.add(batch_dir.name)
            for p in batch_dir.iterdir():
                if not p.is_file() or _is_transient_tmp(p.name):
                    continue
                if p.name in _BATCH_LEVEL_NAMES or p.name.startswith("_"):
                    continue
                for suffix in _BATCH_SUB_TASK_SUFFIXES:
                    if p.name.endswith(suffix):
                        tasks.add(p.name[: -len(suffix)])
                        break

    launched_dir = root / "launched"
    if launched_dir.is_dir():
        for p in launched_dir.iterdir():
            if not p.is_file() or _is_transient_tmp(p.name):
                continue
            m = _LAUNCHED_NAME_RE.match(p.name)
            if m is not None:
                tasks.add(m.group("task"))

    return tasks


def verify_all(home: Path, project: str) -> dict:
    """Multi-task ``verify`` (design §3.1's "--all"): one three-state report per task
    discovered by :func:`_enumerate_tasks`, plus a project-level per-kind summary.

    Returns::

        {
          "project": ..., "epoch": <int>,
          "tasks": {"<task>": <verify() report>, ...},
          "summary": {
            "<kind>": {
              "tasks_seen": <int>,  # how many tasks' reports include this kind at all
              "ok": <int>, "degraded": <int>, "unverifiable": <int>,
              "any_degraded": bool,
            }, ...
          },
        }
    """
    tasks = sorted(_enumerate_tasks(home, project))
    task_reports = {t: verify(home, project, t) for t in tasks}

    summary: dict[str, dict] = {}
    for report in task_reports.values():
        for kind, kind_report in report["kinds"].items():
            agg = summary.setdefault(
                kind,
                {"tasks_seen": 0, "ok": 0, "degraded": 0, "unverifiable": 0, "any_degraded": False},
            )
            agg["tasks_seen"] += 1
            if kind_report["state"] == STATE_OK:
                agg["ok"] += 1
            elif kind_report["state"] == STATE_DEGRADED:
                agg["degraded"] += 1
                agg["any_degraded"] = True
            else:
                agg["unverifiable"] += 1

    return {
        "project": project,
        "epoch": _read_epoch(home, project),
        "tasks": task_reports,
        "summary": summary,
    }


def _verify_latest_path(home: Path, project: str) -> Path:
    return state_dir(home, project) / "verify-latest.json"


def write_verify_latest(home: Path, project: str, report: dict) -> Path:
    """Persist a ``verify_all`` report to ``ledger-state/verify-latest.json`` (design §3.1:
    consumed by the hourly sweep + a coordinator's §0 glance at a project's ledger health).
    Hand-rolled temp+``os.replace`` (this module cannot import ``atomic`` — ``atomic.py``
    already imports ``ledger`` for its own facade chokepoints, so the reverse import would
    cycle): a reader never observes a partially-written report. Not itself a ledgered
    event — this file is the shadow ledger's OWN diagnostic output, not a sidecar the
    census tracks."""
    path = _verify_latest_path(home, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.monotonic_ns()}"
    data = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return path


# ─── baseline snapshot (1b-2 fix1 P1-B: migration-noise real fix) ─────────────────

# Closed source/writer identity for baseline events — minted ONLY by baseline() below
# (deliberately NOT added to `ledger append`'s --source argparse whitelist: the append
# subcommand must not be able to forge a "this was a vetted deploy-time snapshot" claim;
# same controlled-enum posture as "bash-launcher", one notch tighter).
BASELINE_SOURCE = "baseline-snapshot"
BASELINE_WRITER = "ledger-baseline"


def baseline(home: Path, project: str) -> dict:
    """One-time deploy-time backfill: append an explicit ``op=create,
    source="baseline-snapshot"`` event for every censused sidecar file that exists on
    disk RIGHT NOW but has NO event history in this project's ledger.

    WHY (P1-B): the shadow ledger is an observer that joined mid-stream — sidecar files
    written before enablement have no events, so ``verify`` reports every one of them as
    ``extra`` → DEGRADED **forever**. There is NO automatic decay: ``prune.py``'s
    exclusion lists deliberately skip ``.spawned``/``.submitted`` and never touch
    ``launched/``, and ``dump.py``'s ``handle_cleanup_orphan`` is dry-run by default
    behind a manual ``--apply``. A permanently-saturated DEGRADED poisons the C0
    four-week three-state trend data AND masks real drift (the sweep alarm only fires
    once per saturation, see install/ledger-verify-sweep.sh).

    HONESTY CONTRACT: a baseline event is NOT a witnessed write. It records "the
    observer joined here; this file existed with these bytes at that moment",
    permanently distinguishable by ``source="baseline-snapshot"`` (never "python" /
    "bash-launcher") — verify's ``events_by_source`` surfaces the count to reviewers.

    IDEMPOTENT by relpath-has-any-event: a relpath with ANY event history — even a
    delete tombstone — is skipped. Re-running never double-fills (last-write-wins alone
    would make re-runs *appear* harmless while still appending duplicate lines; the
    skip keeps the ledger physically clean too). Deliberate consequence: a file whose
    ledger state says deleted-but-it-exists stays an honest ``extra`` → DEGRADED — that
    is real post-observation drift and MUST NOT be baselined away. Physical-line
    idempotence needs one more guard (P2-2): a TORN TAIL (unparseable final line —
    crash mid-append) is sealed with a newline BEFORE minting, mirroring
    :func:`_seal_short_write` — otherwise the first minted event glues onto the partial
    line (one corrupt line swallowing both) and a re-run, unable to see that relpath in
    replay, would physically mint it AGAIN. Seal failure refuses the run (fail-closed;
    ``refused`` in the result) rather than knowingly minting a corrupt first line.

    HONEST COUNTING (P2-1): ``appended`` is the CONFIRMED-landed count — after the mint
    loop the ledger is re-replayed and only relpaths that now hold a parseable event are
    counted. :func:`record` is fail-open (an append failure degrades to the spool, or is
    dropped entirely if even the spool is unwritable), so "record() was invoked N times"
    is NOT evidence N events landed; ``unconfirmed`` carries the shortfall explicitly.

    SCOPE = exactly what verify can see (``_enumerate_tasks`` × ``_scan_actual``,
    covered AND unverifiable censused kinds — an UNVERIFIABLE kind's baseline event is
    inert for today's verdict but keeps a future promotion from re-saturating). A file
    verify cannot enumerate cannot DEGRADE it, so it is not baselined either.

    Same ``ledger_shadow_projects`` gate as ``append`` (enforced by the CLI handler,
    which also fail-closes on a readiness-probe failure BEFORE calling this).
    """
    ledger_state, torn_tail, corrupt_lines = replay(home, project)
    sealed = False
    if torn_tail:
        try:
            fd = os.open(str(ledger_path(home, project)), os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, b"\n")
            finally:
                os.close(fd)
        except OSError as e:
            return {"project": project, "refused": f"torn-tail seal failed: {e}"}
        sealed = True
    filled: set[str] = set()
    skipped_existing = 0
    skipped_cross_task = 0
    for task in sorted(_enumerate_tasks(home, project)):
        actual = _scan_actual(home, project, task)
        for rp, (kind, chash) in sorted(actual.items()):
            if rp in ledger_state:
                skipped_existing += 1
                continue
            if rp in filled:
                # Same relpath already claimed under an earlier task THIS run — a
                # cross-task duplicate (attribution yielded to the first claimer),
                # NOT "existing history"; counted apart so the CLI never conflates
                # the two (P1-α CLI-wording fix).
                skipped_cross_task += 1
                continue
            ref = LedgerWrite(
                home=home,
                project=project,
                task=task,
                kind=kind,
                writer=BASELINE_WRITER,
                source=BASELINE_SOURCE,
            )
            record(ref, home / rp, op=OP_CREATE, content_hash=chash)
            filled.add(rp)
    post_state, _, _ = replay(home, project)
    confirmed = sum(1 for rp in filled if rp in post_state)
    return {
        "project": project,
        "refused": None,
        "appended": confirmed,
        "attempted": len(filled),
        "unconfirmed": len(filled) - confirmed,
        "skipped_existing": skipped_existing,
        "skipped_cross_task": skipped_cross_task,
        "torn_tail_sealed": sealed,
        "corrupt_lines": corrupt_lines,
    }


# ─── CLI: `handoff ledger {verify,tail,append,probe,baseline}` ────────────────────


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="handoff ledger",
        description="HF-v2 Phase 1a event ledger — additive shadow observer (no gating, "
        "no SOT flip; see docs/ledger-writer-census.md).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_verify = sub.add_parser(
        "verify", help="per-file-kind x covered-op three-state report (single task or --all)"
    )
    p_verify.add_argument("--project", required=True)
    verify_target = p_verify.add_mutually_exclusive_group(required=True)
    verify_target.add_argument("--task")
    verify_target.add_argument(
        "--all", action="store_true", help="scan every task with a live sidecar breadcrumb"
    )

    p_tail = sub.add_parser("tail", help="print the last N raw events")
    p_tail.add_argument("--project", required=True)
    p_tail.add_argument("-n", "--lines", type=int, default=20)

    p_append = sub.add_parser(
        "append", help="manually append one event (debugging / operator use, not the write path)"
    )
    p_append.add_argument("--project", required=True)
    p_append.add_argument("--task", required=True)
    p_append.add_argument("--kind", required=True)
    p_append.add_argument("--op", required=True, choices=[OP_CREATE, OP_UPDATE, OP_DELETE, OP_QUARANTINE])
    p_append.add_argument("--relpath", required=True, help="sidecar path relative to $HANDOFF_HOME")
    p_append.add_argument("--content-hash", default=None, dest="content_hash")
    # 1b-2 (launcher slice): the bash launcher (install/auto-continue.sh) emits its
    # events through THIS subcommand — bash has no facade import path, and the launchd
    # environment has no handoff console-script on PATH, so the launcher calls this CLI
    # by absolute path. 1b-3 adds the second machine identity on the same contract: the
    # VS Code extension (extension/src/handoffLedger.ts) also has no facade import path
    # and calls this CLI by absolute path, claiming --source vscode-extension --writer
    # extension.ts. ``choices=`` is a CLOSED whitelist, not a free string: "python"
    # stays reserved for the real facade chokepoints (the anti-forgery invariant), and
    # argparse rejects anything outside the enum. Defaults reproduce the pre-1b-2
    # behavior exactly (no flag ⇒ cli-manual/cli-manual, no delete_reason).
    p_append.add_argument(
        "--source",
        choices=["cli-manual", "bash-launcher", "vscode-extension"],
        default="cli-manual",
    )
    p_append.add_argument(
        "--writer",
        choices=["cli-manual", "auto-continue.sh", "extension.ts"],
        default="cli-manual",
    )
    p_append.add_argument(
        "--delete-reason",
        default=None,
        dest="delete_reason",
        help="tombstone semantics for op=delete (e.g. the launcher's mv-to-launched claim)",
    )

    p_probe = sub.add_parser("probe", help="readiness probe: pre-create + writability-check ledger-state/")
    p_probe.add_argument("--project", required=True)

    p_baseline = sub.add_parser(
        "baseline",
        help="deploy-time backfill: append an explicit baseline-snapshot create event for "
        "every censused sidecar present on disk with no ledger history (idempotent; "
        "kills the pre-enablement extra→DEGRADED migration noise honestly)",
    )
    p_baseline.add_argument("--project", required=True)

    return p


def main(argv: list[str] | None = None) -> int:
    from handoff_fanout import config as _config

    args = _build_parser().parse_args(argv)
    home = _config.home_dir()

    if args.cmd == "verify":
        if args.all:
            report = verify_all(home, args.project)
            write_verify_latest(home, args.project, report)
        else:
            report = verify(home, args.project, args.task)
        print(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True))
        return 0

    if args.cmd == "tail":
        events = tail(home, args.project, args.lines)
        for event in events:
            print(json.dumps(event, ensure_ascii=False, sort_keys=True))
        return 0

    if args.cmd == "append":
        # Explicit operator action, but gated by the SAME switch as the automatic facade
        # double-write (design P2-7 fix): without this, any session on the box could
        # forge an arbitrary event for a project that never opted into the shadow ledger
        # and flip `verify`'s three-state report. source/writer come from a CLOSED
        # argparse whitelist (default "cli-manual"; the 1b-2 launcher passes
        # "bash-launcher"/"auto-continue.sh") — never "python", which stays reserved for
        # the real facade chokepoints, so `verify` can still surface a manual-event
        # count for reviewer visibility (see `manual_events`).
        cfg = _config.load(home)
        if not cfg.ledger_enabled_for(args.project):
            print(
                f"refused: project {args.project!r} is not in ledger_shadow_projects "
                "(`handoff ledger append` is gated by the same switch as the automatic "
                "double-write)",
                file=sys.stderr,
            )
            return 1
        ref = LedgerWrite(
            home=home,
            project=args.project,
            task=args.task,
            kind=args.kind,
            writer=args.writer,
            source=args.source,
        )
        record(
            ref,
            home / args.relpath,
            op=args.op,
            content_hash=args.content_hash,
            delete_reason=args.delete_reason,
        )
        print(f"appended {args.op} {args.kind} {args.relpath}")
        return 0

    if args.cmd == "probe":
        ok, reason = ensure_spool_ready(home, args.project)
        print(f"{'OK' if ok else 'FAIL'}: {reason}")
        return 0 if ok else 1

    if args.cmd == "baseline":
        # Same gate as `append` (an ungated baseline could flood an un-opted-in
        # project's ledger into existence and flip its verify report).
        cfg = _config.load(home)
        if not cfg.ledger_enabled_for(args.project):
            print(
                f"refused: project {args.project!r} is not in ledger_shadow_projects "
                "(`handoff ledger baseline` is gated by the same switch as the automatic "
                "double-write)",
                file=sys.stderr,
            )
            return 1
        # P2-1: fail-closed readiness probe BEFORE minting (mirrors `ledger probe`).
        # A fresh enablement with no ledger-state/ would otherwise silently drop every
        # spool record of a failed append (`_spool_record` never first-mkdirs — by
        # design) while the CLI still printed a healthy-looking count.
        ok, reason = ensure_spool_ready(home, args.project)
        if not ok:
            print(
                f"refused: readiness probe failed ({reason}) — run "
                f"`handoff ledger probe --project {args.project}` and fix ledger-state/ "
                "before baselining",
                file=sys.stderr,
            )
            return 1
        result = baseline(home, args.project)
        if result.get("refused"):
            print(f"refused: {result['refused']}", file=sys.stderr)
            return 1
        line = (
            f"baseline: {result['project']} appended={result['appended']} "
            f"(confirmed-landed of {result['attempted']} attempted) "
            f"skipped(existing-history)={result['skipped_existing']} "
            f"skipped(cross-task-duplicate)={result['skipped_cross_task']}"
        )
        if result["torn_tail_sealed"]:
            line += " [torn tail sealed before minting]"
        if result["corrupt_lines"]:
            line += f" [pre-existing corrupt_lines={result['corrupt_lines']} — see verify]"
        print(line)
        if result["unconfirmed"]:
            print(
                f"⚠️  baseline: {result['unconfirmed']} event(s) did NOT land in the "
                "ledger (append failed — check ledger-state/spool.jsonl); fix and re-run.",
                file=sys.stderr,
            )
            return 1
        return 0

    return 2
