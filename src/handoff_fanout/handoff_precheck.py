"""v5.4 retro-evidence precheck: collect Phase 0 / Phase 1 state into a JSON
artifact that the next dump-handoff invocation gates on.

This module has two surfaces:

  * A library API (used by tests and by the dump gate to compute hashes).
  * A CLI (`handoff-precheck`) that the AI invokes after closing a task to
    emit a `precheck/<task>.retro.evidence.json` file.

Spec source of truth: ``docs/PROTOCOL.md`` Part II §13 (the v5.4 retro-evidence gate).

The Phase 0 / Phase 1 schemas are intentionally lightweight skeletons —
the precheck CLI captures what the workspace can prove (git HEAD, last
commit age, machine fingerprint) and leaves the per-item ✅/⚠️/❌/skip
status to the caller, who supplies it via ``--phase0-status`` /
``--phase1-status`` flags or a ``--phase-status-file`` JSON payload.
The dump-side gate enforces that all 10 items carry a known status.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from handoff_fanout import atomic
from handoff_fanout import config as _config

EVIDENCE_SCHEMA_VERSION = "5.5.0"
# The gate accepts any version in this set so an in-flight v5.4.1 evidence file
# (written by the previous release, consumed by the next dump) still passes
# during the migration window — spec §2.5 / R2-P1-5. The builder always emits
# EVIDENCE_SCHEMA_VERSION; the older entries exist only for read compatibility.
SUPPORTED_EVIDENCE_SCHEMA_VERSIONS = (EVIDENCE_SCHEMA_VERSION, "v5.4.1")
EVIDENCE_KIND_RETRO = "retro"
EVIDENCE_KIND_AGGREGATE = "fan_in_aggregate"

# ─── codex audit gate constants (spec §3.5 / §4.4 / §1.7) ───────────────────
# These constants pin the four audit modes, the convergence bounds, and the
# disposition vocabulary that the retro_gate G0-G9 path enforces (mandate ON
# since Phase D, 2026-05-30). (History: Phase A shipped the evidence capability
# with the mandate OFF, recording the block without enforcing it.)

AUDIT_MODE_FULL = "full_codex_audit"
AUDIT_MODE_EMPTY_DIFF = "empty_diff_attestation"
AUDIT_MODE_DOCS_ONLY = "docs_only_light_audit"
AUDIT_MODE_BYPASS = "codex_unavailable_bypass"
AUDIT_MODES = (
    AUDIT_MODE_FULL,
    AUDIT_MODE_EMPTY_DIFF,
    AUDIT_MODE_DOCS_ONLY,
    AUDIT_MODE_BYPASS,
)

# Convergence bounds (spec §4.4): MAX_AUDIT_RUNS caps the audit→fix→re-audit
# loop (initial audit counts as run 1); MAX_INDEP_REVIEW caps independent
# refute reviews so a refuted finding cannot livelock the gate.
MAX_AUDIT_RUNS = 3
MAX_INDEP_REVIEW = 2

DISPOSITION_FIXED = "fixed"
DISPOSITION_REFUTED = "independent_reviewer_refuted"
DISPOSITION_OWNER_OVERRIDE = "owner_override"
DISPOSITION_DEFERRED = "deferred"
DISPOSITION_TYPES = (
    DISPOSITION_FIXED,
    DISPOSITION_REFUTED,
    DISPOSITION_OWNER_OVERRIDE,
    DISPOSITION_DEFERRED,
)

AUDIT_SEVERITIES = ("P0", "P1", "P2", "P3")
# Only P2/P3 may be deferred (recorded, not blocking). P0/P1 must be fixed,
# independently refuted, or owner-overridden (spec §3.1 / G4 / G8).
DEFERRABLE_SEVERITIES = ("P2", "P3")

PHASE0_KEYS = ("memory", "tests", "audit", "commit", "code_review")
PHASE1_KEYS = ("codex", "claude_md", "l2_memory", "tests", "prs")
PHASE_STATUS_VALID = {"✅", "⚠️", "❌", "skip"}

# Any non-✅ status is a claim that an item was partial / skipped / failed.
# Such a claim is meaningless without a reason, so the gate (and the CLI
# that emits evidence) require one. ✅ ("done") needs no explanation.
STATUS_REQUIRING_REASON = {"⚠️", "❌", "skip"}

# ─── retrieval-pull (predecessor_lesson_backref) vocabulary ─────────────────
# The optional structured back-reference a closing session records for each
# predecessor lesson it consumed at session start (component 1 / L1 keystone):
# 前任课 X → 已应用 (applied) / 已被取代 (superseded, name the new lesson) /
# 不相关 (not_relevant, give the reason). A non-"applied" disposition REQUIRES a
# reason — the same "a non-✅ claim is meaningless without a reason" invariant the
# phase status carries. This field is OPTIONAL (warn-mode L1): when omitted the
# evidence payload is byte-for-byte identical to a pre-backref payload.
BACKREF_DISPOSITIONS = ("applied", "superseded", "not_relevant")

# ─── lesson_disposition vocabulary (component 5 / L2 — honest "no new lesson") ─
# The optional single-value record of what this hop did about CAPTURING a lesson
# (distinct from BACKREF_DISPOSITIONS above, which records consuming PREDECESSOR
# lessons): 新课 (new_lesson) / earned 显式「本棒例行·无新课」(no_novel_lesson_attested) /
# 沿用前任课无新增 (carried_forward). The fleet learning canary (built later) uses
# this to EXCLUDE honest lesson-less hops from its lessons-per-handoff denominator,
# so nobody is forced to manufacture cargo-cult lessons just to clear the floor.
# ``no_novel_lesson_attested`` and ``carried_forward`` REQUIRE a reason (an honest
# attestation must say WHY there was nothing novel / what was carried) — ``new_lesson``
# is the unremarkable default and its reason is OPTIONAL. This field is OPTIONAL
# (warn-mode L2): when omitted the evidence payload is byte-for-byte identical to a
# pre-lesson_disposition payload (the same conditional-fold invariant as backref).
LESSON_DISPOSITIONS = ("new_lesson", "no_novel_lesson_attested", "carried_forward")
# The two dispositions whose meaning is an ASSERTION of absence — they must justify it.
LESSON_DISPOSITIONS_REQUIRING_REASON = ("no_novel_lesson_attested", "carried_forward")

# ─── closeout_obligations vocabulary (the third status-vector / warn-mode) ──────
# The optional THIRD status-vector (after PHASE0_KEYS / PHASE1_KEYS): a scope-by-delivery
# closeout contract that turns the soft text rule ⑬「交棒前先复盘」into a machine-checkable
# vector. It separates the two things that rule conflated:
#   * sedimentation_always — lesson + retro-evidence, done on EVERY coordinator handoff (✅).
#   * the rest (audit / doc_mapping / release / sync_pipeline / postmortem) — done BY-DELIVERY,
#     each either an artifact-pass (✅) or an explicit N/A (skip + reason).
# Each item reuses the phase status vocabulary (:data:`PHASE_STATUS_VALID`); ``skip`` is already
# in :data:`STATUS_REQUIRING_REASON`, so an N/A item NATURALLY requires a reason ("N/A + why").
# This vector is OPTIONAL and uses the same CONDITIONAL-FOLD invariant as
# ``predecessor_lesson_backref`` / ``lesson_disposition`` (NOT the always-present merge that
# phase0/phase1 use): when omitted the evidence payload is byte-for-byte identical to a
# pre-closeout payload (DEFAULT-OFF = zero behavior change). Semantics: sedimentation_always =
# every hop (should be ✅); audit = only when there were code changes; doc_mapping = only when
# instructions/architecture/config changed; release = only on user-visible delivery;
# sync_pipeline = only when artifacts changed; postmortem = only when this hop had an
# incident/regression. The dump-side gate is WARN-ONLY (advisory, never blocking) — see
# ``dump._run_closeout_obligations_gate``. Spec: ``docs/PROTOCOL.md`` Part II §13.5.
CLOSEOUT_KEYS = (
    "sedimentation_always",
    "audit",
    "doc_mapping",
    "release",
    "sync_pipeline",
    "postmortem",
)

# ─── closure_attestation vocabulary (the ship-live closure gate / DEFAULT-ON) ───
# The optional structured「闭环证书」: a list of per-deliverable attestations that BIND a
# claimed "completed / user-visible delivery" to specific LIVE evidence. This is the
# machine-checkable substitute for the soft「彻底闭环」rule — and it is deliberately built
# to AVOID the undecidability wall that killed ``field-verify-guard`` (lesson-sw-coord-p67):
# the gate NEVER parses prose to decide "is this really shipped". Instead each entry is a
# STRUCTURED record the closing session supplies; the gate only checks existence + structural
# completeness + binding (decidable — like ``retro_gate`` checks phase status, like
# ``deploy-audited`` checks byte binding), never the TRUTH of the assertion.
#
# Each entry has a ``deliverable`` (non-empty str) + a ``kind``:
#   * ``shipped`` — REQUIRES ``deployed`` (SHA / deploy path / merged-main commit — WHERE it
#     went live) AND ``verified`` (cmd → observed effect — behavior-verify, NOT "我觉得好了").
#   * ``skip``    — REQUIRES ``reason`` (this deliverable is N/A / nothing to ship). Mirrors the
#     phase-status「skip 须带理由」anti-hollow invariant: an N/A must justify itself, so a false
#     all-skip is an EXPLICIT, auditable lie (同信任域: the gate raises the floor + makes hiding
#     visible — it cannot stop a determined liar in the same trust domain, p58).
#
# OPTIONAL + CONDITIONAL-FOLD (same invariant as closeout / backref / lesson_disposition): when
# omitted / empty the key does not appear and the payload (+ ``evidence_hash``) is byte-for-byte
# identical to a pre-closure payload (so existing flows / tests are byte-unaffected). When
# supplied it is validated (malformed → ``ValueError``; garbage never enters the hashed payload)
# then folded into the hashed payload (binding it — tampering invalidates ``evidence_hash``).
# The BLOCKING dump-side gate that reads it lives in ``retro_gate._validate_closure_gate``.
# Spec: ``docs/PROTOCOL.md`` Part II §13.6.
CLOSURE_KINDS = ("shipped", "skip")
# The closeout key whose ``✅`` is the structured "user-visible delivery happened this hop"
# signal that the closure gate keys off (NEVER parsed from prose — see retro_gate).
CLOSURE_TRIGGER_CLOSEOUT_KEY = "release"

MODE_NORMAL = "normal"
MODE_FORENSIC_RETRO = "forensic_retro"
MODE_VALID = {MODE_NORMAL, MODE_FORENSIC_RETRO}

TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")


# ─── locks ──────────────────────────────────────────────────────────────────


def locks_dir(project: str) -> Path:
    """Project-scoped locks directory; created lazily."""
    return _config.home_dir() / project / "locks"


def precheck_dir(project: str) -> Path:
    """Where retro evidence JSON lives by default."""
    return _config.home_dir() / project / "precheck"


# ─── F5 candidate 1: per-task context cache ─────────────────────────────────
# The audit collection chain (``precheck`` → ``audit-run`` → ``audit-disposition`` →
# ``audit-close``) forces every command to repeat the same ``--task``/``--project``/
# ``--workspace`` triple. ``precheck`` (the chain's first command) writes a small
# cache of its resolved (project, workspace) pair here, keyed by task id; the later
# commands consult it ONLY when the caller omits BOTH ``--project`` and ``--workspace``
# (an explicit value on either flag always wins — unchanged, existing behaviour).
#
# v2 (post external-review fix — a flat ``$HANDOFF_HOME``-level file keyed by task id
# ALONE was rejected: two DIFFERENT projects racing the same task slug — a realistic
# name collision, e.g. both picking "q2-sec-audit" — would silently clobber each
# other's cache, and a later omitted-args call could then write audit findings into
# the WRONG project's workspace. That is exactly the "silent cross-project write"
# this engine's own design principles forbid elsewhere (config.py's "never guess a
# mode" — the isolation-mode accessor returns ``None`` rather than pick one).
#
# Fixed by keying the cache per-PROJECT (``home/<project>/context/<task>.json`` —
# the SAME per-project directory convention as ``precheck_dir``/``locks_dir``; two
# projects physically cannot collide, each writes only its own file) and, on the
# read side (which does not know ``project`` yet — that is the entire point), by
# SCANNING every project's own cache for the task id and returning a match ONLY when
# EXACTLY ONE project has one. Two (or more) projects racing the same task slug is
# then a detected AMBIGUITY, not a silent pick: ``load_task_context`` returns
# ``None`` and the caller falls through to the pre-existing cwd-default resolution
# (always safe — that is what every call already did before this feature existed).
#
# v3 (post workflows deep-review, same round): two more gaps closed —
#   * ``write_task_context`` now takes the SAME per-(project, task) directory lock
#     ``append_disposition``/``append_dispositions_batch`` already use for their
#     write-side critical section. ``atomic_replace`` alone guarantees the FILE is
#     never torn/corrupted, but says nothing about which of two concurrent writers
#     for the identical (project, task) "wins" — the lock makes that a serialized,
#     one-at-a-time write instead of raw filesystem-timing luck. Reads stay
#     lock-free (mirrors ``load_dispositions`` having none while its writers do) —
#     ``atomic_replace`` already guarantees a reader never observes a torn file.
#   * ``load_task_context`` now enforces ``TASK_CONTEXT_TTL_SECONDS`` against the
#     recorded ``written_at``: a cache past its TTL is treated exactly like an
#     absent one (``None`` → the caller's existing cwd-default fallback), with a
#     loud WARN so a stale-cache miss is observable, not silent. Without this, a
#     multi-day-old leftover (workspace never moved, so the existing
#     workspace.exists() staleness check alone would NOT catch it) would still be
#     trusted as current — the same "silently trust an old resolution" risk class
#     as the cross-project collision, just via staleness instead of ambiguity.
#
# v4 (post R4 external review — gemini, "Cross-Project Context Bleed"): the v3
# "exactly one project has a live cache → trust it" rule has a gap the v2 fix
# didn't cover — TIME-STAGGERED collision. v2/v3 only detect ambiguity when TWO
# caches for the same slug already coexist; if project A's chain wrote its cache
# and project B's chain LATER calls an omitted-args command for the SAME slug
# BEFORE B has written its own cache, the scan sees exactly A's one entry, calls
# it unambiguous, and silently routes B's command into A's workspace. Fixed by
# adding a SECOND signal beyond cache *count*: cache *ownership*, via the real
# per-session id every Claude Code invocation already carries
# (``CLAUDE_CODE_SESSION_ID`` / :func:`resolve_session_id`). ``write_task_context``
# now records the writer's session id; ``load_task_context`` partitions candidates
# into "own" (same real session — trusted, generous TTL), "positively foreign"
# (a DIFFERENT real session — excluded outright, at any age: this fully closes the
# hole for the realistic case where both sides are actual Claude Code sessions),
# and "unknown" (no real session id on one/both sides — the pre-v4 heuristic,
# narrowed to a much shorter TTL since it is the only remaining population that
# still carries the original collision risk). Every auto-resolution is also now
# logged unconditionally (:func:`_log_context_resolved`) so even the residual
# "unknown" window is observable, not silent. See ``load_task_context``'s own
# docstring for the full bucket rules.
#
# v5 (post R5 external review — cross-vendor + workflows deep-audit, RED on v4):
# v4's "own" bucket carried a hidden, FALSE assumption: that a matching real
# ``CLAUDE_CODE_SESSION_ID`` proves the resolution still targets the SAME
# PROJECT the writer meant. It doesn't — one real Claude Code session (e.g. a
# coordinator session that manages several projects, exactly this engine's own
# primary operator pattern) can legitimately pivot from project A to a brand-new
# project B it has NEVER touched before, then call an omitted-args command for a
# REUSED task slug (e.g. "fix-bug") — B has no cache of its own yet, so the scan
# still finds exactly one ("own") candidate: A's. v4 trusted that for a full
# workday (:data:`TASK_CONTEXT_TTL_SECONDS` was 24h) purely because it was
# "confirmed same session" — audited proof (real repro, not paper reasoning):
# ``landed_on_a=True, landed_on_b=False``. The audit also flagged the resulting
# self-contradiction: the "own" bucket (24h) was WIDER than the "unknown" bucket
# (15 min) even though "own" is not actually the safer population once identity
# is decoupled from intent.
#
# Two other fix directions were evaluated and rejected before landing on the TTL
# reduction below (see the worker report / commit message for the full writeup):
#   * cwd-vs-cached-project mismatch as a disqualifying signal — rejected: this
#     candidate's own reproduction has ``project-cli-b`` NEVER having run
#     ``precheck`` before the misrouting call, so no ``$HANDOFF_HOME/project-cli-b``
#     directory exists yet at scan time — "does cwd look like an ALREADY-KNOWN
#     other project" has nothing to match against for the literal repro. A
#     broader "cwd's own default-resolved name differs from the cached project"
#     check would also actively break the feature's core value proposition:
#     ``test_load_task_context_own_session_confirmed_and_trusted_full_ttl`` and
#     the whole reason this cache exists is that a LATER chain step (audit-run)
#     is expected to be invoked from a DIFFERENT cwd than the one ``precheck``
#     resolved (an orchestrating script/session cwd, not the project's own
#     directory) — rejecting on cwd mismatch would silently defeat the cache for
#     most of its real, legitimate call sites, not just the attack scenario.
#   * a new "session's most-recently-touched project" pointer artifact — rejected:
#     adds a persistent new artifact + write path (Case-B-style build/maintain
#     cost) yet STILL cannot detect the literal repro's first-ever touch of a
#     brand-new project (there is, by construction, no prior activity record for
#     ``project-cli-b`` to compare against) — real complexity for a narrower win
#     than the plain TTL fix below already provides.
# There is no signal available at call time that can PROVE "same session, same
# project intent" beyond the passage of time — a real session can pivot projects
# at any moment with zero observable trace beforehand. The honest fix is
# therefore to bound how long "same session" alone is trusted, not to pretend
# the ambiguity can be resolved to zero. :data:`TASK_CONTEXT_TTL_SECONDS` is cut
# from 24h to 1h: this directly removes the "own wider than unknown" self-
# contradiction (1h is still wider than the unconfirmed bucket's 15 min, but by
# 4x — a deliberate, bounded "confirmed identity buys some extra trust" margin,
# not the previous unbounded 96x blank check) and narrows Finding 1's exposure
# from "any time within a workday" to "at most 1h after precheck, AND only if
# that exact window contains both a project-pivot AND a reused task slug" — a
# quantified residual, not an elimination (see the worker report's §5 for why
# that residual is accepted this round). :data:`TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS`
# was independently re-examined and does NOT need a matching change: its 15-min
# bound was never derived from the "same session ⇒ same intent" assumption this
# round disproved — it was always sized for "session identity is unavailable at
# all", which this round's finding does not touch.
#
# R6 (post THIRD external-audit round on this candidate — two independent
# workflows-deep-review passes converging on the same low-risk residual gap
# after v5's TTL fix already closed most of the exposure): the two candidates
# above ("cwd-vs-cached-project mismatch" and a new "most-recently-touched
# project" pointer) were rejected in v5 for good reason — but the audit noted
# neither rejection ruled out a much narrower, purely-observational version of
# the first: not "cwd basename differs from the cached project" (the common,
# legitimate shape of most real chained calls — see the v5 comment above), but
# "cwd basename equals the name of a DIFFERENT project that is ALREADY known
# (has its own directory under $HANDOFF_HOME)". That is a much stronger,
# rarer signal — it means the caller's cwd itself looks like it IS another
# real project, not merely "some orchestrator directory" — and it costs
# nothing beyond escalating :func:`_log_context_resolved`'s existing
# unconditional INFO line to a WARN in that specific case. No new artifact, no
# new gate, no change to which (project, workspace) is returned — see
# :func:`_cwd_matches_known_other_project`.
def context_dir(project: str) -> Path:
    """Per-project directory for the --task context cache."""
    return _config.home_dir() / project / "context"


def _task_context_path(project: str, task: str) -> Path:
    return context_dir(project) / f"{task}.json"


# How long a cached (project, workspace) resolution is trusted before it's treated
# as absent. 1h (v5, DOWN from 24h — see the "v5" comment on ``load_task_context``
# below for the full audited-repro reasoning): a real Claude Code session being
# the confirmed WRITER does not prove it still means the same PROJECT — the same
# session can legitimately pivot to a brand-new project at any moment with zero
# observable trace. 1h is sized to cover one realistic round of chain activity
# without a genuine break (a codex audit run plus author/AI disposition review)
# while bounding how long a stale/leftover-intent cache can silently keep
# steering omitted-args calls — NOT "a full workday with breaks", which was v4's
# incorrect premise (breaks are exactly when a session can pivot projects
# undetected). Applies ONLY to a resolution CONFIRMED to belong to the caller's
# own real Claude Code session (see v4/v5 comments on ``load_task_context``
# below) — the unconfirmed heuristic path uses the much shorter
# :data:`TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS`.
TASK_CONTEXT_TTL_SECONDS = 60 * 60

# v4 (post R4 external review — "time-staggered cross-project collision" / Cross-
# Project Context Bleed, see load_task_context): when a resolution CANNOT be
# confirmed as the caller's own via a real per-session id (either side lacks
# ``CLAUDE_CODE_SESSION_ID`` and fell back to the cwd-derived fingerprint — which
# the whole point of this feature is to let DIFFER between precheck's cwd and a
# later chained command's cwd, so it can never confirm identity), the resolution
# falls back to the pre-v4 task-slug-only heuristic. That heuristic cannot tell
# "genuinely ours" from "some other, unrelated chain that happens to reuse the
# same task slug", so its trust window is bounded far more tightly than the
# confirmed-session TTL above: minutes, not a workday. This does not need to cover
# a whole audit-collection session — only genuinely back-to-back commands typed by
# hand in one sitting outside Claude Code (tests / bare-shell / CI use this path
# exclusively, since none of them set ``CLAUDE_CODE_SESSION_ID``).
TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS = 15 * 60


def _age_seconds(written_at: datetime) -> float:
    return (datetime.now(UTC) - written_at).total_seconds()


def _warn_context_expired(project: str, task: str, age_seconds: float, ttl_seconds: float) -> None:
    """The record is excluded either way (caller always treats this as absent) —
    but a NEGATIVE ``age_seconds`` (the recorded ``written_at`` is in the future
    relative to now: clock skew, or a hand-edited/corrupt timestamp) is a
    fundamentally different condition from genuine staleness, and printing it
    through the "expired" wording (e.g. a confusing ``-2.00h old``) would mislead
    whoever reads the log into thinking the cache is simply old. Distinguish the
    wording so the two conditions read differently even though both correctly
    exclude the record."""
    if age_seconds < 0:
        sys.stderr.write(
            f"WARN task-context-anomalous-timestamp: {project}/{task} context cache has a "
            f"written_at {abs(age_seconds) / 3600:.2f}h in the FUTURE relative to now (TTL "
            f"{ttl_seconds / 3600:.2f}h) — clock skew or a corrupt timestamp, not staleness; "
            "ignoring; pass --project/--workspace explicitly or re-run precheck\n"
        )
        return
    sys.stderr.write(
        f"WARN task-context-expired: {project}/{task} context cache is "
        f"{age_seconds / 3600:.2f}h old (TTL {ttl_seconds / 3600:.2f}h) "
        "— ignoring; pass --project/--workspace explicitly or re-run precheck\n"
    )


def _log_context_resolved(task: str, project: str, workspace: Path, via: str) -> None:
    """v4: UNCONDITIONAL observability line for every auto-resolved (omitted
    --project/--workspace) context-cache hit. This does not, by itself, prevent a
    wrong resolution — it makes one OBSERVABLE (in the caller's own terminal / logs)
    instead of a purely silent cross-project redirect, which is what let the R4
    external review's "Cross-Project Context Bleed" scenario go undetected: the
    misrouted command would otherwise print nothing distinguishing it from a normal
    cwd-default run. ``via`` is ``"session"`` (confirmed via a matching real
    Claude Code session id — the strong, v4-hardened path) or ``"slug-heuristic"``
    (the pre-v4 fallback path, only reachable when session ids are unavailable).
    """
    sys.stderr.write(
        f"INFO task-context-resolved: {task} -> project={project} workspace={workspace} "
        f"(via={via})\n"
    )


def _cwd_matches_known_other_project(project: str, home: Path) -> tuple[str, Path] | None:
    """R6 (post THIRD external-audit round — workflows deep-review, two
    independent convergences on this exact low-risk addition): a purely
    READ-ONLY cross-check for the ``own``-bucket branch of
    :func:`load_task_context`, deliberately narrower than the naive
    "cwd basename != cached project name" comparison the v5 comment above
    explicitly rejected as a disqualifying signal. That naive comparison is
    the COMMON, LEGITIMATE shape of nearly every real chained call (``audit-run``
    etc. invoked from an orchestrator/coordinator cwd that is NOT the resolved
    project's own directory) — using it here would flood the log with WARNs on
    the overwhelming majority of normal, correct auto-resolutions and train
    operators to ignore it (the exact failure mode the audit warned against).

    The precise, narrower condition: does the caller's cwd basename equal the
    name of a DIFFERENT project that already has its OWN directory under
    ``$HANDOFF_HOME`` (i.e. a project that has itself run ``precheck``/some
    other command before — a real, previously-known project, not just any
    arbitrary orchestrator directory name)? Only in that specific case does an
    ``own``-bucket cache hit look suspicious enough to escalate the log level:
    the cwd itself looks like it IS another known project, yet the
    session-confirmed cache is about to route the call somewhere else. Still
    just a stronger prior for "possibly worth a human glance" — not proof of
    misrouting (see :func:`load_task_context`'s v5 comment on why no signal at
    call time can prove intent) — so it changes ONLY the log line, never the
    resolution actually returned.

    R7 (post cross-vendor audit — codex, final pre-merge round-up review):
    NEVER raises. ``Path.cwd()`` (``os.getcwd()``) raises ``FileNotFoundError``
    (an ``OSError`` subclass) if the process's current working directory has
    been deleted or is otherwise unreachable — a real, if rare, condition (a
    directory removed out from under a long-lived shell/session). This
    function is a purely observational cross-check on the already-successful
    ``own``-bucket branch of :func:`load_task_context`; letting a cwd lookup
    failure propagate would turn a call that should cleanly resolve from the
    session cache into a hard crash. Degrade to ``None`` (the same "nothing
    suspicious found" result as a genuine non-match) — the caller falls back
    to its existing plain INFO log, never the escalated WARN, which is the
    correct read: an unreadable cwd carries no evidence either way.

    R8 (post cross-vendor audit — codex, final consolidated pre-merge round-up
    review): returns the already-resolved ``cwd`` alongside the matched
    project name on a hit, instead of just the name. The one caller
    (:func:`load_task_context`'s ``own``-bucket branch) previously took only
    the name back and then called ``Path.cwd()`` a SECOND time itself to
    render the WARN message — a narrow but real TOCTOU window (if the cwd
    became unreachable between this function's own guarded call and the
    caller's unguarded one, that second, unprotected call would raise and
    crash a purely observational WARN branch). Returning the value we already
    successfully obtained removes the second syscall entirely rather than
    merely wrapping it in another try/except.
    """
    try:
        cwd = Path.cwd()
    except OSError:
        return None
    cwd_name = cwd.name
    if cwd_name == project:
        return None
    if cwd_name in _candidate_projects(home):
        return cwd_name, cwd
    return None


def write_task_context(task: str, project: str, workspace: Path) -> None:
    """Best-effort cache write — NEVER raises (a cache-write failure must never fail
    the real ``precheck`` invocation that resolved this project/workspace pair).

    Locked per (project, task) — mirrors ``append_disposition`` /
    ``append_dispositions_batch``'s write-side locking convention, so two racing
    writers for the SAME (project, task) serialize instead of leaving "whose value
    wins" to raw filesystem-write-timing.

    v4: also records the writer's own :func:`resolve_session_id` (``session_id`` +
    ``session_id_kind``) so a later read (:func:`load_task_context`) can tell
    whether a candidate cache was written by the SAME real Claude Code session
    doing the reading — the fix for the R4-flagged time-staggered cross-project
    collision. Best-effort like the rest of this function: if session resolution
    somehow raises, the cache write still proceeds without the session fields
    (degrading gracefully to the pre-v4 slug-only heuristic on read, never failing
    the write).
    """
    try:
        session_id, session_id_kind = resolve_session_id()
    except Exception:  # pragma: no cover - resolve_session_id has no known raise path
        session_id, session_id_kind = None, None
    lock_path = locks_dir(project) / f"{task}.context.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with atomic.acquire_dir_lock(lock_path, retries=5, wait_seconds=0.2):
            payload = {
                "task": task,
                "project": project,
                "workspace": str(workspace),
                "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            if session_id is not None:
                payload["session_id"] = session_id
                payload["session_id_kind"] = session_id_kind
            atomic.atomic_replace(
                _task_context_path(project, task),
                json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            )
    except (OSError, atomic.LockAcquisitionError):
        pass


# Top-level dirs under $HANDOFF_HOME that are never a project — mirrors the skip-set
# every other project-enumeration loop in this codebase already uses (worktree.py's
# ``_iter_projects`` / reclaim.py / prune.py's ``SPECIAL_DIRS``). Kept local (not
# imported from those modules) to avoid a new cross-module dependency for one set
# literal; grow it in lockstep if a sibling module's set ever grows.
_NON_PROJECT_TOP_LEVEL_DIRS = frozenset({"locks", "_recovery", "_gc_quarantine"})


def _candidate_projects(home: Path) -> list[str]:
    if not home.exists():
        return []
    return sorted(
        p.name for p in home.iterdir() if p.is_dir() and p.name not in _NON_PROJECT_TOP_LEVEL_DIRS
    )


def _parse_context_record(project: str, task: str) -> dict | None:
    """Read + schema-validate ``home/<project>/context/<task>.json`` into a raw
    record dict, or ``None`` on any absent / corrupt / mismatched / vanished-
    workspace file. NEVER raises. Deliberately does NOT apply any TTL — staleness
    means different things to different callers (:func:`_load_one_task_context`
    uses the confirmed-session TTL; :func:`load_task_context`'s scan applies TTL
    per-record depending on session confirmation — see its v4 comment), so this
    function hands back ``written_at`` and lets each caller decide. Read-only —
    deliberately NOT lock-guarded (mirrors ``load_dispositions`` having none while
    its writer does): ``atomic_replace`` already guarantees a reader never observes
    a torn/partial file, so there is nothing an extra read-side lock would add.

    Returns ``{"workspace": Path, "written_at": datetime (tz-aware),
    "session_id": str | None, "session_id_kind": str | None}``.
    """
    try:
        data = json.loads(_task_context_path(project, task).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    cached_project = data.get("project")
    workspace_raw = data.get("workspace")
    written_at_raw = data.get("written_at")
    # The payload's own "project" field must agree with the directory it was found
    # under — a defensive check against a hand-edited / copy-pasted file, never
    # trusted on mismatch (never guess which of the two to believe).
    if not isinstance(cached_project, str) or cached_project != project:
        return None
    if not TASK_ID_RE.match(cached_project):
        return None
    if not isinstance(workspace_raw, str) or not workspace_raw:
        return None
    if not isinstance(written_at_raw, str):
        return None
    try:
        written_at = datetime.fromisoformat(written_at_raw)
    except ValueError:
        return None
    if written_at.tzinfo is None:
        written_at = written_at.replace(tzinfo=UTC)
    workspace = Path(workspace_raw)
    if not workspace.exists():
        return None
    session_id = data.get("session_id")
    session_id_kind = data.get("session_id_kind")
    return {
        "workspace": workspace,
        "written_at": written_at,
        "session_id": session_id if isinstance(session_id, str) else None,
        "session_id_kind": session_id_kind if isinstance(session_id_kind, str) else None,
    }


def _load_one_task_context(project: str, task: str) -> tuple[str, Path] | None:
    """Read + validate ``home/<project>/context/<task>.json``, or ``None`` on any
    absent / corrupt / mismatched / expired / stale file. Applies the generous
    confirmed-session TTL (:data:`TASK_CONTEXT_TTL_SECONDS`) — this single-project
    lookup is used where the caller already knows ``project`` out-of-band (tests,
    ``prune``), so there is no cross-project ambiguity to worry about; only
    staleness."""
    rec = _parse_context_record(project, task)
    if rec is None:
        return None
    age_seconds = _age_seconds(rec["written_at"])
    if age_seconds < 0 or age_seconds > TASK_CONTEXT_TTL_SECONDS:
        _warn_context_expired(project, task, age_seconds, TASK_CONTEXT_TTL_SECONDS)
        return None
    return project, rec["workspace"]


def load_task_context(task: str) -> tuple[str, Path] | None:
    """Look up the cached (project, workspace) pair for ``task`` WITHOUT already
    knowing ``project`` — that's the whole point (see module comment above).

    v4 (post R4 external review — "Cross-Project Context Bleed" / time-staggered
    collision): the v3 design ("exactly one project has a live cache → trust it,
    two-or-more → refuse") has a gap independent reviewer (gemini) proved real: it
    only detects ambiguity when TWO caches already coexist. If project A's chain
    has already run ``precheck`` (writing A's cache) and project B's chain LATER
    calls e.g. ``audit-run --task <same-slug>`` with omitted args BEFORE B has
    written its own cache, the scan finds exactly A's one entry, calls it
    unambiguous, and silently routes B's command into A's workspace — a genuine
    cross-project write, not merely a missed convenience.

    The fix adds a SECOND signal beyond "how many projects have a cache for this
    slug": WHO wrote each cache, via the real per-session id every Claude Code
    invocation already carries (``CLAUDE_CODE_SESSION_ID`` — see
    :func:`resolve_session_id`, and ``write_task_context`` which now records it).
    Three buckets, each project's cache falls into exactly one:

      * **own** — both the write and this read have a REAL Claude Code session id
        (``session_id_kind == "claude-uuid"``, not the cwd-derived fallback
        fingerprint) AND they're equal, i.e. the SAME session wrote it. Trusted
        under :data:`TASK_CONTEXT_TTL_SECONDS` — v5 (post R5 external review):
        this is now a bounded 1h, NOT "a chain may span a workday" (v4's premise,
        proven false by an audited repro — see the "v5" comment above
        :data:`TASK_CONTEXT_TTL_SECONDS`'s definition: same session does not mean
        same project intent forever). Exactly one ``own`` match → returned
        immediately, regardless of how many OTHER (foreign / unknown) caches
        exist for the same slug — a confirmed-own match is not ambiguous just
        because strangers share the slug. Two-or-more ``own`` matches (rare: one
        session touched >1 project under the same slug) → refuse, loudly.
      * **positively foreign** — both sides have a real session id and they
        DIFFER: this is definitive proof the cache belongs to a DIFFERENT,
        unrelated Claude Code session. EXCLUDED outright, at ANY age — this is
        exactly the scenario the R4 review flagged, and it is now impossible for
        the realistic case where both the writer and the reader are actual Claude
        Code sessions (the overwhelming majority of real invocations of this
        engine, which exists specifically to orchestrate Claude Code sessions).
      * **unknown** — session comparison is INCONCLUSIVE (either side lacks a real
        session id and fell back to the cwd-derived fingerprint — expected to
        differ between precheck's cwd and a later chained command's cwd by
        design, so it can neither confirm nor refute ownership). This is the
        pre-v4 task-slug-only heuristic, preserved for callers where no real
        session id is available (bare-shell / manual / test invocations — the
        ONLY population that still carries the original collision risk), but now
        bounded by the far shorter :data:`TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS`
        instead of the workday-long TTL. Exactly one ``unknown`` match (and zero
        ``own`` matches) → returned; two-or-more → refuse (the pre-v4 collision
        detection, unchanged for this narrower population).

    Zero matches in any bucket → ``None`` (no cache — the pre-existing
    behaviour). Every successful auto-resolution — either bucket — is logged via
    :func:`_log_context_resolved` (unconditional stderr line) so a silent
    cross-project redirect can never again go unobserved even in the remaining
    residual (``unknown``) window. Any refusal path falls straight through to the
    caller's own pre-existing cwd-default resolution, which is always safe.
    """
    home = _config.home_dir()
    try:
        caller_session_id, caller_session_kind = resolve_session_id()
    except Exception:  # pragma: no cover - resolve_session_id has no known raise path;
        # guard kept symmetric with write_task_context's identical guard (Finding 3.1,
        # R5 external audit) — a caller-side identity-resolution failure must degrade
        # to the safe "can't confirm ownership" state (never real, never matches any
        # ``own`` candidate), not raise and abort the whole lookup.
        caller_session_id, caller_session_kind = "", "fallback-fingerprint"
    raw = [
        (project, rec)
        for project in _candidate_projects(home)
        if (rec := _parse_context_record(project, task)) is not None
    ]
    if not raw:
        return None

    own: list[tuple[str, dict]] = []
    unknown: list[tuple[str, dict]] = []
    for project, rec in raw:
        both_real = caller_session_kind == "claude-uuid" and rec["session_id_kind"] == "claude-uuid"
        age_seconds = _age_seconds(rec["written_at"])
        if both_real:
            if rec["session_id"] == caller_session_id:
                if 0 <= age_seconds <= TASK_CONTEXT_TTL_SECONDS:
                    own.append((project, rec))
                else:
                    _warn_context_expired(project, task, age_seconds, TASK_CONTEXT_TTL_SECONDS)
            # else: positively foreign session — excluded outright (see docstring).
            continue
        if 0 <= age_seconds <= TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS:
            unknown.append((project, rec))
        else:
            _warn_context_expired(project, task, age_seconds, TASK_CONTEXT_TTL_UNCONFIRMED_SECONDS)

    if len(own) > 1:
        colliding = ", ".join(p for p, _ in own)
        sys.stderr.write(
            f"WARN task-context-collision: task {task!r} has a live, SESSION-CONFIRMED "
            f"context cache in {len(own)} DIFFERENT projects ({colliding}) within this "
            "same Claude Code session — refusing to guess which one; pass "
            "--project/--workspace explicitly\n"
        )
        return None
    if len(own) == 1:
        project, rec = own[0]
        other_project_match = _cwd_matches_known_other_project(project, home)
        if other_project_match is not None:
            # R6: cwd itself looks like an already-known DIFFERENT project, yet
            # the session-confirmed cache is routing here anyway — escalate the
            # normally-INFO observability line to a loud WARN so it's not just
            # observable but actually noticed. Read-only: the resolution below
            # is UNCHANGED (still the cached project/workspace) — see
            # ``_cwd_matches_known_other_project``'s docstring for why this
            # narrower condition (not a plain cwd-vs-cached-project mismatch)
            # was chosen.
            # R8: reuse the cwd already resolved (and OSError-guarded) inside
            # ``_cwd_matches_known_other_project`` instead of calling
            # ``Path.cwd()`` again here — a second, unguarded call would
            # reopen the narrow TOCTOU window R7 closed on the first call.
            other_project, other_cwd = other_project_match
            sys.stderr.write(
                f"WARN task-context-cross-project-own-hit: task {task!r} cwd "
                f"{other_cwd} basename matches an existing OTHER project "
                f"{other_project!r}, but the session-confirmed context cache "
                f"routed this call to project={project} workspace={rec['workspace']} "
                "— routing UNCHANGED (still using the cached resolution); if "
                "unexpected pass --project/--workspace explicitly\n"
            )
        else:
            _log_context_resolved(task, project, rec["workspace"], via="session")
        return project, rec["workspace"]

    if len(unknown) > 1:
        colliding = ", ".join(p for p, _ in unknown)
        sys.stderr.write(
            f"WARN task-context-collision: task {task!r} has a live context cache in "
            f"{len(unknown)} DIFFERENT projects ({colliding}) — refusing to guess which "
            "one; pass --project/--workspace explicitly\n"
        )
        return None
    if len(unknown) == 1:
        project, rec = unknown[0]
        _log_context_resolved(task, project, rec["workspace"], via="slug-heuristic")
        return project, rec["workspace"]
    return None


# ─── §7.8 session fingerprint ───────────────────────────────────────────────


def _machine_id() -> str:
    """Stable per-machine identifier.

    macOS: hardware UUID via ``ioreg`` (revised in D-1 probe — the previous
    spec used ``VSCODE_MACHINE_ID`` env var, which Claude Code does not
    expose to subprocess env on darwin).

    Linux: ``/etc/machine-id`` per systemd convention.

    Other / unavailable: literal ``no-machine-id`` (fingerprint still
    unique through workspace + entry-point components).
    """
    if sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            for line in r.stdout.splitlines():
                if "IOPlatformUUID" in line:
                    # `    "IOPlatformUUID" = "ABCD-..."`
                    val = line.rsplit("=", 1)[-1].strip().strip('"')
                    if val:
                        return val
        except (subprocess.SubprocessError, OSError):
            pass
    elif sys.platform.startswith("linux"):
        for cand in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                v = Path(cand).read_text(encoding="utf-8").strip()
                if v:
                    return v
            except OSError:
                continue
    return "no-machine-id"


def session_fingerprint() -> str:
    """Deterministic fallback fingerprint when ``CLAUDE_CODE_SESSION_ID`` is absent.

    Compose three stable signals:
      * machine UUID (``ioreg`` on macOS, ``machine-id`` on Linux)
      * canonical workspace path (``os.getcwd()`` resolved + lowercased)
      * Claude Code entry-point env var (CLI vs VSCode shell distinguishes)

    Joined with ASCII unit-separator (``\\x1f``) to prevent partial overlap,
    SHA-256 truncated to 32 hex chars (128 bits — collision < 1e-30).
    """
    parts = [
        _machine_id(),
        str(Path(os.getcwd()).resolve()).lower().replace("\\", "/"),
        os.environ.get("CLAUDE_CODE_ENTRYPOINT", "no-entry"),
    ]
    raw = "\x1f".join(parts).encode("utf-8")
    return "fp-" + hashlib.sha256(raw).hexdigest()[:32]


def resolve_session_id() -> tuple[str, str]:
    """Return ``(session_id, session_id_kind)`` per §7.8.

    Primary key is the ``CLAUDE_CODE_SESSION_ID`` env var (Claude Code emits
    a UUID per session). If absent or empty, fall back to fingerprint.
    """
    raw = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if raw:
        return raw, "claude-uuid"
    return session_fingerprint(), "fallback-fingerprint"


# ─── §7.5 canonical hash ────────────────────────────────────────────────────


def canonical_json_bytes(payload: dict) -> bytes:
    """UTF-8 canonical JSON: sorted keys, no whitespace, no BOM.

    The exact byte layout the dump-side gate will rehash, so any
    re-serialization must produce identical bytes.
    """
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_evidence_hash(payload: dict) -> str:
    """SHA-256 of the canonical payload, excluding the ``evidence_hash`` field.

    Implements §7.5: hash is over everything except the field that stores
    the hash itself (otherwise self-reference makes verification impossible).
    """
    p = dict(payload)
    p.pop("evidence_hash", None)
    return hashlib.sha256(canonical_json_bytes(p)).hexdigest()


def compute_retro_evidence_hash(evidence_file: Path) -> str:
    """SHA-256 over the entire file bytes (including ``evidence_hash`` field).

    This is what v4 autoclose stores in ``old_ready.retro_evidence_hash``.
    Distinct from ``evidence_hash`` because it covers serialization too.
    """
    return hashlib.sha256(evidence_file.read_bytes()).hexdigest()


# ─── git baseline ───────────────────────────────────────────────────────────


def _git(args: list[str], cwd: Path) -> str:
    try:
        r = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            cwd=str(cwd),
        )
        return (r.stdout or "").strip()
    except (subprocess.SubprocessError, OSError):
        return ""


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _last_commit_age_sec(workspace: Path) -> int:
    """Seconds since the last commit's committer timestamp (or ``-1`` if unknown)."""
    iso = _git(["log", "-1", "--format=%cI"], workspace)
    if not iso:
        return -1
    try:
        ts = datetime.fromisoformat(iso)
    except ValueError:
        return -1
    return int((datetime.now(ts.tzinfo) - ts).total_seconds())


def session_commits(workspace: Path) -> tuple[list[str], str]:
    """Snapshot the commit SHAs this session is responsible for.

    Returns ``(commits, source)``. Preferred source is everything ahead of the
    upstream (``@{upstream}..HEAD``) — the local commits not yet on origin,
    i.e. this session's unpushed work. When no upstream is configured we fall
    back to the last few commits (``--max-count=5``) and flag the source so the
    re-align consumer can treat it more conservatively.

    Deterministic ``list[str]`` (newest-first, git's natural order) — never a
    set — so it serializes stably into the evidence hash.
    """
    out = _git(["rev-list", "@{upstream}..HEAD"], workspace)
    if out:
        return out.split(), "upstream"
    # Either everything is pushed, or there is no upstream. Distinguish by
    # probing for an upstream ref; absent → conservative fallback.
    has_upstream = _git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], workspace
    )
    if has_upstream:
        return [], "upstream"  # clean: all local work already pushed
    fallback = _git(["rev-list", "--max-count=5", "HEAD"], workspace)
    return (fallback.split() if fallback else []), "fallback"


# ─── phase status assembly ──────────────────────────────────────────────────


def _empty_phase(keys: tuple[str, ...]) -> dict:
    return {k: {"status": "skip", "reason": "unsupplied"} for k in keys}


def merge_phase_status(
    base: dict,
    overrides: dict | None,
    valid_keys: tuple[str, ...],
) -> dict:
    """Merge user-supplied per-item status onto a skeleton.

    Unknown keys are ignored (the dump gate only checks ``valid_keys``).
    """
    out = dict(base)
    if not overrides:
        return out
    for k, v in overrides.items():
        if k not in valid_keys:
            continue
        if isinstance(v, str):
            out[k] = {"status": v}
        elif isinstance(v, dict):
            out[k] = dict(v)
    return out


# ─── retrieval-pull back-reference validation ───────────────────────────────


def _validate_backref(entries: object) -> list[dict]:
    """Normalize + validate the ``predecessor_lesson_backref`` list.

    Each entry must be a dict with a non-empty ``predecessor_lesson`` (str) and a
    ``disposition`` in :data:`BACKREF_DISPOSITIONS`; ``reason`` (str) is REQUIRED
    and non-empty when the disposition is not ``"applied"`` (for ``"superseded"``
    it should name the new lesson). Raises :class:`ValueError` on any malformed
    entry so garbage can never be folded into the hashed payload. Returns a fresh
    list of dicts normalized to exactly the canonical keys (extra keys dropped).
    """
    if not isinstance(entries, list):
        raise ValueError(
            f"predecessor_lesson_backref must be a list of dicts; got {type(entries).__name__}"
        )
    out: list[dict] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(
                f"predecessor_lesson_backref[{i}] must be a dict; got {type(entry).__name__}"
            )
        lesson = entry.get("predecessor_lesson")
        if not isinstance(lesson, str) or not lesson.strip():
            raise ValueError(
                f"predecessor_lesson_backref[{i}].predecessor_lesson must be a non-empty str"
            )
        disposition = entry.get("disposition")
        if disposition not in BACKREF_DISPOSITIONS:
            raise ValueError(
                f"predecessor_lesson_backref[{i}].disposition must be one of "
                f"{list(BACKREF_DISPOSITIONS)}; got {disposition!r}"
            )
        norm: dict = {
            "predecessor_lesson": lesson.strip(),
            "disposition": disposition,
        }
        reason = entry.get("reason")
        reason_stripped = reason.strip() if isinstance(reason, str) else ""
        if disposition != "applied" and not reason_stripped:
            raise ValueError(
                f"predecessor_lesson_backref[{i}].reason is required (non-empty) when "
                f"disposition={disposition!r} (for 'superseded', name the new lesson)"
            )
        if reason_stripped:
            norm["reason"] = reason_stripped
        out.append(norm)
    return out


def _validate_lesson_disposition(value: object) -> dict:
    """Normalize + validate the ``lesson_disposition`` single value (component 5).

    ``value`` must be a dict with a ``disposition`` in :data:`LESSON_DISPOSITIONS`
    and, for the two absence-asserting dispositions
    (:data:`LESSON_DISPOSITIONS_REQUIRING_REASON`), a non-empty ``reason`` (str) —
    an honest "no new lesson" must say WHY. ``new_lesson`` may carry an optional
    reason. Raises :class:`ValueError` on any malformed input so garbage can never
    be folded into the hashed payload. Returns a fresh dict normalized to exactly
    the canonical keys (``disposition`` + optional ``reason``; extra keys dropped).
    """
    if not isinstance(value, dict):
        raise ValueError(f"lesson_disposition must be a dict; got {type(value).__name__}")
    disposition = value.get("disposition")
    if disposition not in LESSON_DISPOSITIONS:
        raise ValueError(
            f"lesson_disposition.disposition must be one of "
            f"{list(LESSON_DISPOSITIONS)}; got {disposition!r}"
        )
    norm: dict = {"disposition": disposition}
    reason = value.get("reason")
    reason_stripped = reason.strip() if isinstance(reason, str) else ""
    if disposition in LESSON_DISPOSITIONS_REQUIRING_REASON and not reason_stripped:
        raise ValueError(
            f"lesson_disposition.reason is required (non-empty) when "
            f"disposition={disposition!r} (attest WHY there was no novel lesson / "
            "what was carried forward)"
        )
    if reason_stripped:
        norm["reason"] = reason_stripped
    return norm


def _validate_closeout(value: object) -> dict:
    """Normalize + validate the ``closeout_obligations`` status-vector (the third vector).

    Mirrors the conditional-fold validators above (:func:`_validate_backref` /
    :func:`_validate_lesson_disposition`): a fail-fast validator whose job is to guarantee
    garbage can NEVER be folded into the hashed payload. ``value`` must be a dict mapping a
    key in :data:`CLOSEOUT_KEYS` to a status entry (a ``{"status": ..., "reason"?: ...}`` dict,
    or a bare status string — both forms are accepted, mirroring :func:`merge_phase_status`).
    Each status must be in :data:`PHASE_STATUS_VALID`; a status in
    :data:`STATUS_REQUIRING_REASON` (⚠️/❌/skip — including the ``skip`` that encodes "N/A")
    REQUIRES a non-empty ``reason``, so an N/A item naturally carries its justification.

    Unknown-key policy: an unknown top-level key (not in :data:`CLOSEOUT_KEYS`) raises
    :class:`ValueError`. This is DELIBERATELY stricter than :func:`merge_phase_status` (which
    silently DROPS unknown phase keys): like the other two conditional-fold validators this is
    a fail-fast guard, the keys ARE an enum, and an unrecognized obligation name is malformed
    input that must not ride into the hashed payload. Extra keys WITHIN an entry dict are
    dropped to the canonical shape (same as :func:`_validate_backref`). Returns a fresh dict
    normalized to exactly ``{key: {"status": ..., "reason"?: ...}}`` (canonical keys only).
    """
    if not isinstance(value, dict):
        raise ValueError(f"closeout_obligations must be a dict; got {type(value).__name__}")
    out: dict = {}
    for key, entry in value.items():
        if key not in CLOSEOUT_KEYS:
            raise ValueError(
                f"closeout_obligations key {key!r} must be one of {list(CLOSEOUT_KEYS)}"
            )
        status, reason = _status_and_reason(entry)
        if status not in PHASE_STATUS_VALID:
            raise ValueError(
                f"closeout_obligations[{key!r}].status must be one of "
                f"{sorted(PHASE_STATUS_VALID)}; got {status!r}"
            )
        reason_stripped = reason.strip() if isinstance(reason, str) else ""
        if status in STATUS_REQUIRING_REASON and not reason_stripped:
            raise ValueError(
                f"closeout_obligations[{key!r}].reason is required (non-empty) when "
                f"status={status!r} (only ✅ may omit it; 'skip' encodes an N/A item, so "
                "give the reason it does not apply)"
            )
        norm: dict = {"status": status}
        if reason_stripped:
            norm["reason"] = reason_stripped
        out[key] = norm
    return out


def _validate_closure_attestation(value: object) -> list[dict]:
    """Normalize + validate the ``closure_attestation`` list (the「闭环证书」).

    Mirrors the other conditional-fold validators (:func:`_validate_backref` /
    :func:`_validate_closeout`): a fail-fast validator whose ONLY job is to guarantee garbage
    can NEVER be folded into the hashed payload. It is purely STRUCTURAL — it asserts the
    presence + shape of the binding fields, NEVER the truth of any assertion (the whole point
    of the design: validate existence + completeness + binding, decidable; do not try to decide
    "is this really live" — that is the undecidable question that killed field-verify, p67).

    ``value`` must be a non-empty list of dicts. Each entry must carry a non-empty
    ``deliverable`` (str) and a ``kind`` in :data:`CLOSURE_KINDS`:
      * ``kind == "shipped"`` → REQUIRES non-empty ``deployed`` (str) AND non-empty ``verified``
        (str). ``deployed`` = WHERE it went live (SHA / deploy path / merged-main commit);
        ``verified`` = the behavior-verify (cmd → observed effect).
      * ``kind == "skip"``    → REQUIRES a non-empty ``reason`` (str): why this deliverable is
        N/A / nothing to ship (the anti-hollow invariant — an N/A must justify itself).

    Raises :class:`ValueError` on any malformed entry. Returns a fresh list normalized to
    exactly the canonical keys per ``kind`` (extra keys dropped, same as the other validators).
    """
    if not isinstance(value, list):
        raise ValueError(f"closure_attestation must be a list of dicts; got {type(value).__name__}")
    if not value:
        raise ValueError("closure_attestation must be a non-empty list (omit it entirely if N/A)")
    out: list[dict] = []
    for i, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValueError(f"closure_attestation[{i}] must be a dict; got {type(entry).__name__}")
        deliverable = entry.get("deliverable")
        if not isinstance(deliverable, str) or not deliverable.strip():
            raise ValueError(f"closure_attestation[{i}].deliverable must be a non-empty str")
        kind = entry.get("kind")
        if kind not in CLOSURE_KINDS:
            raise ValueError(
                f"closure_attestation[{i}].kind must be one of {list(CLOSURE_KINDS)}; got {kind!r}"
            )
        norm: dict = {"deliverable": deliverable.strip(), "kind": kind}
        if kind == "shipped":
            for fld in ("deployed", "verified"):
                raw = entry.get(fld)
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError(
                        f"closure_attestation[{i}].{fld} is required (non-empty) when "
                        f"kind='shipped' (deployed=WHERE it went live: SHA/path/merged-commit; "
                        "verified=behavior-verify: cmd → observed effect)"
                    )
                norm[fld] = raw.strip()
        else:  # skip
            reason = entry.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(
                    f"closure_attestation[{i}].reason is required (non-empty) when kind='skip' "
                    "(an N/A deliverable must say WHY there was nothing to ship)"
                )
            norm["reason"] = reason.strip()
        out.append(norm)
    return out


# ─── evidence builder ───────────────────────────────────────────────────────


def build_evidence(
    *,
    task_id: str,
    project: str,
    workspace: Path,
    mode: str = MODE_NORMAL,
    nonce: str | None = None,
    phase0: dict | None = None,
    phase1: dict | None = None,
    codex_audit: dict | None = None,
    predecessor_lesson_backref: list[dict] | None = None,
    lesson_disposition: dict | None = None,
    closeout_obligations: dict | None = None,
    closure_attestation: list[dict] | None = None,
) -> dict:
    """Assemble + hash a retro-evidence payload.

    Callers typically supply per-item status via ``phase0`` / ``phase1``;
    when omitted, every item defaults to ``skip`` with reason ``unsupplied``
    which the dump-side gate will reject (so missing input is detected).

    ``codex_audit`` is the optional Phase A audit block (see
    :func:`handoff_fanout.codex_audit.build_codex_audit_block`). When omitted
    the payload is byte-for-byte identical to a pre-5.5.0 retro evidence (minus
    the schema version), so existing flows are unaffected. When present it is
    folded into the hashed payload — tampering with the block invalidates
    ``evidence_hash``.

    ``predecessor_lesson_backref`` (retrieval-pull / L1 keystone) is the optional
    structured back-reference recording which predecessor lessons this closing
    session consumed and what it did with each (see :func:`_validate_backref`).
    Omitted / empty → the payload is byte-for-byte identical to today's (warn-mode
    invariant). When supplied it is validated then folded into the hashed payload
    (so it is bound to the evidence — an independent consumer's score the next
    session can't silently forge).

    ``lesson_disposition`` (component 5 / L2) is the optional single-value record of
    what this hop did about CAPTURING a lesson ({new_lesson, no_novel_lesson_attested,
    carried_forward}; the latter two require a reason — see
    :func:`_validate_lesson_disposition`). It lets the fleet canary exclude honest
    lesson-less hops from its denominator so nobody manufactures cargo-cult lessons.
    Same conditional-fold invariant: omitted → byte-identical; supplied → validated
    then folded into the hashed payload.

    ``closeout_obligations`` (the third status-vector / warn-mode) is the optional
    scope-by-delivery closeout contract ({sedimentation_always, audit, doc_mapping, release,
    sync_pipeline, postmortem}; each ✅ artifact-pass or skip+reason N/A — see
    :func:`_validate_closeout`). SAME conditional-fold invariant as the two above: omitted /
    empty → the payload is byte-for-byte identical to today's (DEFAULT-OFF = zero behavior
    change); supplied → validated then folded into the hashed payload. The dump-side gate that
    reads it is WARN-ONLY (advisory, never blocking).

    ``closure_attestation`` (the「闭环证书」/ ship-live closure gate) is the optional list of
    per-deliverable attestations binding a claimed delivery to LIVE evidence (each ``shipped`` →
    deployed + verified, or ``skip`` → reason — see :func:`_validate_closure_attestation`). SAME
    conditional-fold invariant: omitted / empty → byte-identical; supplied → validated then folded
    into the hashed payload (bound to the evidence). UNLIKE closeout, the dump-side gate that reads
    it (:func:`retro_gate._validate_closure_gate`) is BLOCKING (DEFAULT-ON / ship-live) — but it
    only fires on a structured ``closeout_obligations.release == ✅`` declaration, never on prose.
    """
    if mode not in MODE_VALID:
        raise ValueError(f"mode must be one of {sorted(MODE_VALID)}; got {mode!r}")

    sid, sid_kind = resolve_session_id()
    head = _git(["rev-parse", "HEAD"], workspace) or "(unknown)"
    sess_commits, sess_source = session_commits(workspace)

    payload: dict = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "evidence_kind": EVIDENCE_KIND_RETRO,
        "task_id": task_id,
        "project": project,
        "workspace": str(workspace.resolve()),
        "mode": mode,
        "head_at_precheck": head,
        "head_at_precheck_timestamp": _iso_now(),
        "last_commit_age_sec": _last_commit_age_sec(workspace),
        # 1-B: the commit set this session owns, snapshotted at precheck. The
        # dump-side re-align uses it to prove HEAD only moved because of sibling
        # tabs (these commits still ancestors) before re-aligning evidence.
        "session_commits": sess_commits,
        "session_commits_source": sess_source,
        "session_id": sid,
        "session_id_kind": sid_kind,
        "phase0": merge_phase_status(_empty_phase(PHASE0_KEYS), phase0, PHASE0_KEYS),
        "phase1": merge_phase_status(_empty_phase(PHASE1_KEYS), phase1, PHASE1_KEYS),
        "generated_at": _iso_now(),
    }
    if nonce:
        payload["nonce"] = nonce
    if codex_audit is not None:
        payload["codex_audit"] = codex_audit
    # retrieval-pull (L1): fold in ONLY when supplied & non-empty — exactly the
    # conditional-fold pattern above. Absent → byte-identical to today (warn-mode).
    if predecessor_lesson_backref:
        payload["predecessor_lesson_backref"] = _validate_backref(predecessor_lesson_backref)
    # component 5 (L2): fold in ONLY when supplied — same conditional-fold pattern.
    # Absent → byte-identical to today (warn-mode). Present → validated then hashed.
    if lesson_disposition:
        payload["lesson_disposition"] = _validate_lesson_disposition(lesson_disposition)
    # closeout_obligations (third vector): fold in ONLY when supplied — same conditional-fold
    # pattern. Absent / empty → byte-identical to today (DEFAULT-OFF). Present → validated then
    # hashed (bound to the evidence; the warn-mode gate just surfaces it, never blocks).
    if closeout_obligations:
        payload["closeout_obligations"] = _validate_closeout(closeout_obligations)
    # closure_attestation (the「闭环证书」/ ship-live gate): fold in ONLY when supplied & non-empty
    # — same conditional-fold pattern. Absent / empty → byte-identical to today (additive). Present
    # → validated then hashed (bound to the evidence). The BLOCKING gate is in retro_gate.
    if closure_attestation:
        payload["closure_attestation"] = _validate_closure_attestation(closure_attestation)
    payload["evidence_hash"] = compute_evidence_hash(payload)
    return payload


def write_evidence(payload: dict, output: Path) -> None:
    """Persist evidence via the same atomic + fsync path the dump gate trusts."""
    output.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_with_fsync(
        output,
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
    )


# ─── CLI ────────────────────────────────────────────────────────────────────


def _parse_phase_kv(values: list[str] | None) -> dict:
    """Parse ``--phaseN-status item=status[:reason]`` pairs into a dict.

    Grammar: ``item=status`` or ``item=status:reason text here``. The status
    is everything between ``=`` and the first ``:``; the reason is everything
    after that first ``:`` (verbatim, stripped — colons inside the reason are
    preserved). Valid statuses (✅/⚠️/❌/skip) never contain a colon, so the
    split is unambiguous.
    """
    out: dict[str, dict] = {}
    if not values:
        return out
    for raw in values:
        if "=" not in raw:
            raise SystemExit(f"❌ --phase status pair must be key=value: {raw!r}")
        k, v = raw.split("=", 1)
        k = k.strip()
        v = v.strip()
        if ":" in v:
            status, reason = v.split(":", 1)
            entry: dict = {"status": status.strip()}
            reason = reason.strip()
            if reason:
                entry["reason"] = reason
        else:
            entry = {"status": v}
        out[k] = entry
    return out


def _status_and_reason(entry: object) -> tuple[str | None, str | None]:
    """Normalize a phase-status entry (str or dict) to ``(status, reason)``."""
    if isinstance(entry, str):
        return entry, None
    if isinstance(entry, dict):
        return entry.get("status"), entry.get("reason")
    return None, None


def check_reason_required(statuses: dict, keys: tuple[str, ...], section: str) -> str | None:
    """Return an error string when a non-✅ status lacks a reason, else ``None``.

    Enforces the v5.4 §7.13 invariant at the CLI surface: any ⚠️/❌/skip
    status must carry a reason so retro evidence cannot be a ceremonial
    checkbox. The dump-side gate re-checks this (defence in depth).
    """
    for k, entry in statuses.items():
        if k not in keys:
            continue
        status, reason = _status_and_reason(entry)
        reason_ok = isinstance(reason, str) and reason.strip()
        if status in STATUS_REQUIRING_REASON and not reason_ok:
            return (
                f"ERR-FATAL reason-required: {section}.{k} status={status!r} requires a "
                f"reason — use --{section}-status {k}={status}:<why it was not ✅>"
            )
    return None


def _load_phase_file(path: Path | None) -> dict:
    if not path:
        return {}
    if not path.exists():
        raise SystemExit(f"❌ --phase-status-file not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"❌ --phase-status-file invalid JSON: {e}") from e


def parse_backref_kv(values: list[str] | None) -> list[dict]:
    """Parse ``--predecessor-lesson-backref lesson=disposition[:reason]`` pairs.

    Grammar mirrors :func:`_parse_phase_kv`: ``lesson=disposition`` or
    ``lesson=disposition:reason text here`` (the reason is everything after the
    first ``:``, verbatim). Returns a list of raw dicts (NOT yet validated — the
    builder's :func:`_validate_backref` is the single validation point). Raises
    :class:`SystemExit` for a missing ``=`` (a CLI grammar error), so the caller
    surfaces a clean message, not a traceback.
    """
    out: list[dict] = []
    if not values:
        return out
    for raw in values:
        if "=" not in raw:
            raise SystemExit(
                f"❌ --predecessor-lesson-backref must be lesson=disposition[:reason]: {raw!r}"
            )
        lesson, rest = raw.split("=", 1)
        lesson = lesson.strip()
        rest = rest.strip()
        if ":" in rest:
            disposition, reason = rest.split(":", 1)
            entry: dict = {"predecessor_lesson": lesson, "disposition": disposition.strip()}
            reason = reason.strip()
            if reason:
                entry["reason"] = reason
        else:
            entry = {"predecessor_lesson": lesson, "disposition": rest}
        out.append(entry)
    return out


def _load_backref_file(path: Path | None) -> list[dict] | None:
    """Load a JSON-array backref file. ``None`` when no path; raises SystemExit on
    a missing file or non-array / invalid JSON (clean CLI error, not a traceback).
    The contents are NOT validated here — the builder validates."""
    if not path:
        return None
    if not path.exists():
        raise SystemExit(f"❌ --predecessor-lesson-backref-file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"❌ --predecessor-lesson-backref-file invalid JSON: {e}") from e
    if not isinstance(data, list):
        raise SystemExit("❌ --predecessor-lesson-backref-file must be a JSON array of objects")
    return data


def parse_lesson_disposition(value: str | None) -> dict | None:
    """Parse a single ``--lesson-disposition <enum>[:reason]`` value (component 5).

    Grammar reuses the ``:``-split from :func:`_parse_phase_kv`: ``<enum>`` or
    ``<enum>:reason text here`` (the reason is everything after the first ``:``,
    verbatim). The enum values never contain a ``:`` so the split is unambiguous.
    Returns ``None`` when no value was given (so it stays an omitted optional →
    byte-identical evidence), else a raw dict ``{"disposition": ..., "reason"?: ...}``
    (NOT yet validated — the builder's :func:`_validate_lesson_disposition` is the
    single validation point).
    """
    if value is None:
        return None
    raw = value.strip()
    if ":" in raw:
        disposition, reason = raw.split(":", 1)
        entry: dict = {"disposition": disposition.strip()}
        reason = reason.strip()
        if reason:
            entry["reason"] = reason
    else:
        entry = {"disposition": raw}
    return entry


def parse_closure_kv(values: list[str] | None) -> list[dict]:
    """Parse ``--closure-evidence`` flags into raw closure-attestation entry dicts.

    Grammar (unambiguous; the builder's :func:`_validate_closure_attestation` is the single
    validation point — this only shapes, never validates beyond the split):

      * ``<deliverable>=skip:<reason>``                    → ``{deliverable, kind:"skip", reason}``
      * ``<deliverable>=shipped:<deployed>::<verified>``   → ``{deliverable, kind:"shipped",
        deployed, verified}``

    Split on the FIRST ``=`` (deliverable | rest), then the FIRST ``:`` (kind | payload). For
    ``shipped`` the payload splits on the FIRST ``::`` (``deployed`` | ``verified`` — verbatim,
    so ``verified`` may contain ``:``, ``→``, or further ``::``; ``deployed`` is a simple
    SHA/path/commit so the first ``::`` is the boundary). A grammar error (missing ``=`` / ``:`` /
    the ``shipped`` ``::``) raises :class:`SystemExit` so the caller surfaces a clean message, not
    a traceback. For arbitrarily complex entries use ``--closure-evidence-file`` (a JSON array).
    """
    out: list[dict] = []
    if not values:
        return out
    for raw in values:
        if "=" not in raw:
            raise SystemExit(
                f"❌ --closure-evidence must be <deliverable>=skip:<reason> or "
                f"<deliverable>=shipped:<deployed>::<verified>: {raw!r}"
            )
        deliverable, rest = raw.split("=", 1)
        deliverable = deliverable.strip()
        rest = rest.strip()
        if ":" not in rest:
            raise SystemExit(
                f"❌ --closure-evidence value must be kind:payload (kind ∈ "
                f"{list(CLOSURE_KINDS)}): {raw!r}"
            )
        kind, payload = rest.split(":", 1)
        kind = kind.strip()
        if kind == "shipped":
            if "::" not in payload:
                raise SystemExit(
                    f"❌ --closure-evidence shipped needs <deployed>::<verified>: {raw!r}"
                )
            deployed, verified = payload.split("::", 1)
            out.append(
                {
                    "deliverable": deliverable,
                    "kind": "shipped",
                    "deployed": deployed.strip(),
                    "verified": verified.strip(),
                }
            )
        else:
            out.append({"deliverable": deliverable, "kind": kind, "reason": payload.strip()})
    return out


def _load_closure_file(path: Path | None) -> list[dict] | None:
    """Load a JSON-array closure-attestation file. ``None`` when no path; raises SystemExit on a
    missing file or non-array / invalid JSON (clean CLI error). Contents are NOT validated here —
    the builder validates (mirrors :func:`_load_backref_file`)."""
    if not path:
        return None
    if not path.exists():
        raise SystemExit(f"❌ --closure-evidence-file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"❌ --closure-evidence-file invalid JSON: {e}") from e
    if not isinstance(data, list):
        raise SystemExit("❌ --closure-evidence-file must be a JSON array of objects")
    return data


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="handoff-precheck",
        description=("v5.4 retro-evidence precheck: emit retro.evidence.json for the dump gate."),
    )
    ap.add_argument("--task", required=True, help="kebab-case task ID")
    ap.add_argument(
        "--project",
        default=None,
        help="project slug; defaults to basename(workspace). If BOTH --project and "
        "--workspace are omitted, a context cache from a prior `precheck` call for the "
        "SAME --task is tried first (F5 candidate 1); falls back to basename(workspace) "
        "when no cache exists.",
    )
    ap.add_argument(
        "--workspace",
        default=None,
        help="abs path to project root; defaults to cwd (or the cached context — see --project)",
    )
    ap.add_argument(
        "--mode",
        default=MODE_NORMAL,
        choices=sorted(MODE_VALID),
        help="normal: enforce phase status; forensic_retro: gate is lenient",
    )
    ap.add_argument("--nonce", default=None, help="optional per-task nonce (carried into hash)")
    ap.add_argument(
        "--output",
        default=None,
        help="destination JSON path; defaults to $HANDOFF_HOME/<project>/precheck/<task>.retro.evidence.json",
    )
    ap.add_argument(
        "--phase0-status",
        action="append",
        default=[],
        help="repeatable; item=status[:reason]. ✅ needs no reason; ⚠️/❌/skip "
        "require one, e.g. --phase0-status audit=⚠️:codex pending",
    )
    ap.add_argument(
        "--phase1-status",
        action="append",
        default=[],
        help="repeatable; item=status[:reason]. ⚠️/❌/skip require a reason, "
        "e.g. --phase1-status codex=skip:not a code change",
    )
    ap.add_argument(
        "--phase-status-file",
        default=None,
        help="JSON file with {phase0:{item:status}, phase1:{item:status}}",
    )
    ap.add_argument(
        "--predecessor-lesson-backref",
        action="append",
        default=[],
        dest="predecessor_lesson_backref",
        help="retrieval-pull (warn-mode L1): repeatable; "
        "lesson=disposition[:reason] where disposition ∈ "
        f"{list(BACKREF_DISPOSITIONS)} (reason required for non-'applied'), e.g. "
        "--predecessor-lesson-backref lesson-old=superseded:lesson-new replaces it",
    )
    ap.add_argument(
        "--predecessor-lesson-backref-file",
        default=None,
        dest="predecessor_lesson_backref_file",
        help="path to a JSON array of backref objects; when given it REPLACES the "
        "--predecessor-lesson-backref flags (file wins)",
    )
    ap.add_argument(
        "--lesson-disposition",
        default=None,
        dest="lesson_disposition",
        help="component 5 (warn-mode L2): single value <enum>[:reason] where enum ∈ "
        f"{list(LESSON_DISPOSITIONS)} (reason required for "
        f"{list(LESSON_DISPOSITIONS_REQUIRING_REASON)}), e.g. "
        "--lesson-disposition no_novel_lesson_attested:routine feature, nothing novel",
    )
    ap.add_argument(
        "--closeout-status",
        action="append",
        default=[],
        dest="closeout_status",
        help="closeout_obligations (warn-mode, third vector): repeatable; key=status[:reason] "
        f"where key ∈ {list(CLOSEOUT_KEYS)} and status ∈ {sorted(PHASE_STATUS_VALID)}. ✅ needs "
        "no reason; ⚠️/❌/skip require one ('skip' encodes an N/A item → give why it does not "
        "apply), e.g. --closeout-status release=skip:no user-visible change this hop",
    )
    ap.add_argument(
        "--closure-evidence",
        action="append",
        default=[],
        dest="closure_evidence",
        help="closure_attestation (ship-live closure gate / DEFAULT-ON): repeatable; bind a "
        "claimed delivery to LIVE evidence. <deliverable>=shipped:<deployed>::<verified> "
        "(deployed=SHA/path/merged-commit; verified=cmd→observed effect) OR "
        "<deliverable>=skip:<reason> (N/A — nothing shipped). Required when "
        "--closeout-status release=✅, e.g. "
        "--closure-evidence 'login flow=shipped:abc123::curl /login → 200 + session cookie set'",
    )
    ap.add_argument(
        "--closure-evidence-file",
        default=None,
        dest="closure_evidence_file",
        help="path to a JSON array of closure_attestation objects; when given it REPLACES the "
        "--closure-evidence flags (file wins)",
    )
    ap.add_argument(
        "--no-lock",
        action="store_true",
        help="skip precheck.lock acquisition (advanced; for forensic batch only)",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not TASK_ID_RE.match(args.task):
        sys.stderr.write(f"ERR-FATAL invalid-task-id: {args.task!r}\n")
        return 1

    # F5 candidate 1: when the caller gives NEITHER --project nor --workspace, try the
    # per-task context cache a PRIOR precheck call for this SAME --task may have written
    # (see write_task_context below). An explicit value on EITHER flag always wins — this
    # branch never runs then, so that path is byte-identical to before this feature. When
    # no cache exists (or it's stale — the cached workspace vanished), fall straight
    # through to the existing cwd-default resolution: no new error, no new silent guess,
    # just the same default this command has always had.
    cached = (
        load_task_context(args.task) if args.project is None and args.workspace is None else None
    )
    if cached is not None:
        project, workspace = cached
    else:
        workspace = Path(args.workspace).resolve() if args.workspace else Path.cwd().resolve()
        if not workspace.exists():
            sys.stderr.write(f"ERR-FATAL workspace-missing: {workspace}\n")
            return 1
        project = args.project or workspace.name
        if not TASK_ID_RE.match(project):
            sys.stderr.write(f"ERR-FATAL invalid-project-slug: {project!r}\n")
            return 1

    # Cache the resolved pair for this --task so a later audit-run / audit-disposition /
    # audit-close invocation (possibly from a different cwd) can omit --project/
    # --workspace. Refreshed on EVERY precheck call (including one that hit the cached
    # branch above) so the cache tracks whatever was most recently resolved. Best-effort
    # (never raises) — a cache-write hiccup must never fail the real precheck.
    write_task_context(args.task, project, workspace)

    file_overrides = _load_phase_file(
        Path(args.phase_status_file) if args.phase_status_file else None
    )
    p0 = dict(file_overrides.get("phase0", {}))
    p1 = dict(file_overrides.get("phase1", {}))
    p0.update(_parse_phase_kv(args.phase0_status))
    p1.update(_parse_phase_kv(args.phase1_status))

    reason_err = check_reason_required(p0, PHASE0_KEYS, "phase0") or check_reason_required(
        p1, PHASE1_KEYS, "phase1"
    )
    if reason_err:
        sys.stderr.write(reason_err + "\n")
        return 1

    # retrieval-pull (L1): the file REPLACES the flags (file wins) — warn if both.
    backref_file = _load_backref_file(
        Path(args.predecessor_lesson_backref_file) if args.predecessor_lesson_backref_file else None
    )
    if backref_file is not None:
        if args.predecessor_lesson_backref:
            sys.stderr.write(
                "WARN backref-file-wins: both --predecessor-lesson-backref and "
                "--predecessor-lesson-backref-file given; the file replaces the flags\n"
            )
        backref_raw: list[dict] | None = backref_file
    else:
        backref_raw = parse_backref_kv(args.predecessor_lesson_backref) or None
    # Validate now so a malformed input is a clean nonzero exit (not a traceback)
    # BEFORE we acquire the lock or write anything.
    if backref_raw:
        try:
            _validate_backref(backref_raw)
        except ValueError as e:
            sys.stderr.write(f"ERR-FATAL backref-invalid: {e}\n")
            return 1

    # component 5 (L2): parse + validate now so a malformed value is a clean nonzero
    # exit BEFORE the lock / any artifact is written (mirrors the backref pre-check).
    lesson_disp_raw = parse_lesson_disposition(args.lesson_disposition)
    if lesson_disp_raw:
        try:
            _validate_lesson_disposition(lesson_disp_raw)
        except ValueError as e:
            sys.stderr.write(f"ERR-FATAL lesson-disposition-invalid: {e}\n")
            return 1

    # closeout_obligations (third vector / warn-mode): parse with the SAME key=status[:reason]
    # grammar the phase flags use, then validate now so a malformed value is a clean nonzero
    # exit BEFORE the lock / any artifact is written (mirrors the backref / lesson pre-check).
    closeout_raw = _parse_phase_kv(args.closeout_status) or None
    if closeout_raw:
        try:
            _validate_closeout(closeout_raw)
        except ValueError as e:
            sys.stderr.write(f"ERR-FATAL closeout-status-invalid: {e}\n")
            return 1

    # closure_attestation (ship-live gate): the file REPLACES the flags (file wins) — warn if both.
    # Parse + validate now so a malformed value is a clean nonzero exit BEFORE the lock / any
    # artifact is written (mirrors the backref / lesson / closeout pre-check).
    closure_file = _load_closure_file(
        Path(args.closure_evidence_file) if args.closure_evidence_file else None
    )
    if closure_file is not None:
        if args.closure_evidence:
            sys.stderr.write(
                "WARN closure-file-wins: both --closure-evidence and --closure-evidence-file "
                "given; the file replaces the flags\n"
            )
        closure_raw: list[dict] | None = closure_file
    else:
        closure_raw = parse_closure_kv(args.closure_evidence) or None
    if closure_raw:
        try:
            _validate_closure_attestation(closure_raw)
        except ValueError as e:
            sys.stderr.write(f"ERR-FATAL closure-evidence-invalid: {e}\n")
            return 1

    output = (
        Path(args.output)
        if args.output
        else precheck_dir(project) / f"{args.task}.retro.evidence.json"
    )

    def _do_build_and_write() -> int:
        payload = build_evidence(
            task_id=args.task,
            project=project,
            workspace=workspace,
            mode=args.mode,
            nonce=args.nonce,
            phase0=p0,
            phase1=p1,
            predecessor_lesson_backref=backref_raw,
            lesson_disposition=lesson_disp_raw,
            closeout_obligations=closeout_raw,
            closure_attestation=closure_raw,
        )
        write_evidence(payload, output)
        sys.stdout.write(f"OK precheck-written: {output}\n")
        return 0

    if args.no_lock:
        return _do_build_and_write()

    lock_path = locks_dir(project) / "precheck.lock"
    try:
        with atomic.acquire_dir_lock(lock_path, stale_seconds=300, retries=1, wait_seconds=0.0):
            return _do_build_and_write()
    except atomic.LockAcquisitionError:
        sys.stderr.write(f"ERR-LOCKED precheck-lock-held: {lock_path}\n")
        return 3


if __name__ == "__main__":
    sys.exit(main())
