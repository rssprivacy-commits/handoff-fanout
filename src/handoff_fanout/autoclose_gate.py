"""req3 — the SAFETY GATE for auto-closing audited worker windows.

🔴🔴 SAFETY-CRITICAL. Closing a window ENDS its session (low reversibility): one
mis-close = the owner loses an un-reviewed delivery. The supreme rule is **宁可漏关，
绝不误关** (rather miss a closeable window than ever close a wrong one). Every predicate
is FAIL-SAFE: any uncertainty (missing/unreadable artifact, git unreachable, unparseable
identity, ANY exception) ⇒ DON'T close.

This module is the pure, importable, fully-testable DECISION layer. The runtime driver
(``~/.claude-handoff/supervisor-monitor/autoclose-audited-workers.py``) does the I/O
(winlist detection + invoking ``coord-close-windows.py``); ALL the dangerous judgement
lives here so it can be unit-tested without a GUI.

A worker window auto-closes ⟺ ``gate_task`` returns ``close_ok`` — i.e. ALL 5 predicates
hold (spec req3 §1):

  1. **worker, NOT coordinator** — the ``queue/<task>.singlepane`` sidecar's ``role``
     is ``worker``. A coordinator window is NEVER auto-closed (the close tool also
     hard-protects 🧭 / sw-coord — defense in depth).
  2. **STRONG audited-to-terminal signal, NON-FORGEABLE (P0-1 + P0-2 + pinned parity)** —
     a coordinator-written ``ack/<task>.audit_discharged`` (verdict GREEN) is honored ONLY
     when corroborated by git AND bound to THIS task's own delivery: ``merge_sha`` must
     EQUAL the task's PINNED closing commit (``reclaim._pinned_sha`` — ``old_ready``
     ``commit_hash`` > ``head.json`` ``head_sha``), NOT merely descend from the shared
     spawn base. A base-only lower bound let ANY commit between base and the integration
     head through — FORGE D: a worker that did no work points ``merge_sha`` at *another
     task's* already-merged commit (on main, descends from the shared base) and closes a
     never-audited window. The pinned commit must resolve (unresolvable ⇒ REFUSE, NEVER
     fall back to the base), must be a real ancestor of the integration branch (in-section
     ``git fetch`` then ``merge-base --is-ancestor`` = merged — re-verified against git
     even on the worktree-gone/``reclaim_done`` path: a marker is NEVER terminal proof
     alone, FORGE E), the recorded ``worktree_head == merge_sha`` (no drift), and the LIVE
     worktree HEAD == ``merge_sha`` (the worker-writable signal is EVIDENCE, never
     authority — mirrors ``reclaim.py`` codex-M2/M3 + ``_evaluate_merged``). ``merge_sha
     != spawn_base`` is kept as defense-in-depth. A worktree already reclaimed must carry a
     ``reclaim_done`` AND still pass the merged re-verification (the §6c machinery proved
     it merged + removed it; the gate re-proves merged against git, never on the marker).
     ⛔ Worker self-report (``.worker_reported``/``.submitted``/``.done``) is NEVER a
     trigger; bare ``merge-base --is-ancestor`` is NEVER a standalone signal.
  3. **not in-flight (P0-3)** — the newest transcript's last *conversation* entry kind is
     a SETTLED ``assistant_turn`` AND its idle ≥ threshold. ``running_tool`` /
     ``blocked_on_question`` / ``dangling_tool_result`` / ``none`` / unmapped /
     idle < 0 / unreadable ⇒ REFUSE (the probe's ``idle_long`` fail-OPEN is deliberately
     NOT reused: an AI-titled/unmapped window must never read as idle-enough).
  4. **not dirty** — the live worktree has no uncommitted/untracked changes (the close
     tool additionally never force-closes a save-prompt-blocked window).
  5. **fail-safe** — git unreachable / transcript unreadable / identity unparseable /
     ANY exception ⇒ DON'T close.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard

from handoff_fanout import codex_audit
from handoff_fanout import config as _config
from handoff_fanout import merge_linkage as _merge_linkage
from handoff_fanout import reclaim as _reclaim
from handoff_fanout import worktree as _worktree

# The worker idle floor (spec §1.3): a worker default of 30 min, conservative 60 min.
DEFAULT_IDLE_THRESHOLD_SEC = 1800

# The ONLY last-conversation kind that counts as SETTLED (safe to consider idle). Every
# other kind from last_entry_kind.py's taxonomy is treated as not-settled (REFUSE):
#   running_tool / blocked_on_question — actively working / awaiting the owner;
#   dangling_tool_result — suspected stall OR throttle (could resume) → never close;
#   none / other — no conversation entry / unrecognized → fail-safe.
SETTLED_KIND = "assistant_turn"

CLOSE_OK = "ok"

_GIT_SHA_RE = codex_audit._GIT_SHA_RE  # 7-40 lowercase hex
_HEX16_RE = _reclaim._HEX16_RE  # 16 lowercase hex spawn nonce


@dataclass
class GateDecision:
    """The verdict for one worker window. ``close_ok`` is True ONLY when every predicate
    holds; otherwise it is a FAIL-SAFE refusal carrying a machine ``reason`` + ``detail``.
    """

    close_ok: bool
    reason: str  # machine token; ``CLOSE_OK`` when close_ok, else a refusal token
    detail: str = ""
    nonce: str | None = None  # the worker's spawn nonce (close-token binding) when close_ok
    evidence: dict = field(default_factory=dict)
    task: str | None = None  # the worker's task id, annotated by the git-terminal reconciler
    # (``reconcile_open_worker_windows``) so the driver can WID-bind without re-parsing the
    # title. The signal-path ``gate_task`` leaves it None (unused there) — zero regression.


def _refuse(reason: str, detail: str = "") -> GateDecision:
    return GateDecision(close_ok=False, reason=reason, detail=detail)


def _is_sha(v: object) -> TypeGuard[str]:
    return isinstance(v, str) and bool(_GIT_SHA_RE.match(v))


# ─── discovery (for --sweep) ─────────────────────────────────────────────────


def discharged_tasks(cfg: _config.Config, project: str) -> list[str]:
    """Sorted task ids that have an ``ack/<task>.audit_discharged`` signal (candidates
    the gate must still individually clear). Never raises — an unreadable ack dir → []."""
    ack = cfg.ack_dir(project)
    try:
        return sorted(p.name[: -len(".audit_discharged")] for p in ack.glob("*.audit_discharged"))
    except OSError:
        return []


# ─── predicate 1 + 2 (local half): identity + signal shape + non-vacuous ─────


@dataclass
class _LocalOK:
    merge_sha: str
    base_sha: str
    nonce: str
    pinned: str  # this task's own recorded closing commit (== merge_sha; reclaim parity)


def _corroborate_local(cfg: _config.Config, project: str, task: str) -> GateDecision | _LocalOK:
    """The LOCAL (no-network) half of the signal corroboration: read the signal, prove
    it is well-formed + GREEN + worker-owned + non-vacuous. Returns ``_LocalOK`` (carry
    values for the git half) or a FAIL-SAFE ``GateDecision`` refusal."""
    ack = cfg.ack_dir(project)
    sig = _reclaim._read_json(ack / f"{task}.audit_discharged")
    if not sig:
        # ⛔ No strong signal. Weak self-reports (.worker_reported/.submitted/.done) are
        # NEVER a close trigger — their absence-of-a-real-signal is exactly this refusal.
        return _refuse("no-signal", "ack/<task>.audit_discharged missing/unreadable")
    if sig.get("schema_version") != codex_audit.AUDIT_DISCHARGED_SCHEMA_VERSION:
        return _refuse(
            "signal-schema-unknown",
            f"audit_discharged schema_version {sig.get('schema_version')!r} unsupported (fail-closed)",
        )
    if sig.get("verdict") != "GREEN":  # predicate 2(i)
        return _refuse("verdict-not-green", f"verdict={sig.get('verdict')!r}")
    merge_sha = sig.get("merge_sha")
    if not _is_sha(merge_sha):
        return _refuse("merge-sha-malformed", f"merge_sha={merge_sha!r}")
    wt_head_rec = sig.get("worktree_head")
    if not _is_sha(wt_head_rec):
        return _refuse("worktree-head-malformed", f"worktree_head={wt_head_rec!r}")
    if wt_head_rec != merge_sha:  # P0-1(iv): recorded head must equal the merged commit
        return _refuse(
            "head-drift", f"recorded worktree_head {wt_head_rec[:8]} != merge_sha {merge_sha[:8]}"
        )
    # Hand off to the SHARED local checks (worker role + nonce + base anchor + non-vacuous +
    # pinned-delivery binding), cross-checking the SIGNAL's own nonce against the sidecar.
    return _corroborate_local_shared(cfg, project, task, merge_sha, expected_nonce=sig.get("nonce"))


def _corroborate_local_shared(
    cfg: _config.Config,
    project: str,
    task: str,
    merge_sha: str,
    *,
    expected_nonce: str | None,
) -> GateDecision | _LocalOK:
    """The LOCAL checks SHARED by BOTH the signal path and the git-terminal path: prove the
    window is a worker (not coordinator), carries a well-formed spawn nonce, advanced
    non-trivially past the spawn base, and that ``merge_sha`` is bound to THIS task's OWN
    recorded delivery (``reclaim._pinned_sha``). ``merge_sha`` is supplied by the caller
    (from the discharge signal, or ``:= pinned`` on the git-terminal path). ``expected_nonce``
    is the signal's own nonce (signal path) cross-checked against the sidecar nonce — pass
    ``None`` on the git-terminal path (no signal to cross-check). Returns ``_LocalOK`` (carry
    values for the git half) or a FAIL-SAFE ``GateDecision`` refusal. Refusal tokens + details
    are IDENTICAL to the pre-refactor inline checks (signal-path behavior is byte-equivalent).
    """
    ack = cfg.ack_dir(project)

    # predicate 1: worker, NOT coordinator — authoritative role from the spawn sidecar.
    sidecar = _reclaim._read_json(cfg.queue_dir(project) / f"{task}.singlepane")
    if not sidecar:
        return _refuse("sidecar-missing", "queue/<task>.singlepane missing — can't confirm worker role")
    if sidecar.get("role") != "worker":
        return _refuse(
            "not-worker",
            f"sidecar role={sidecar.get('role')!r} — NEVER auto-close a non-worker/coordinator window",
        )
    nonce = sidecar.get("spawn_nonce")
    if not isinstance(nonce, str) or not _HEX16_RE.match(nonce):
        return _refuse("nonce-malformed", f"sidecar spawn_nonce={nonce!r}")
    if expected_nonce is not None and expected_nonce != nonce:
        return _refuse("nonce-mismatch", "signal nonce != sidecar spawn_nonce")

    # P0-2 base anchor: the spawn-time ack/<task>.worktree base_sha — written BEFORE the
    # worker ran, INDEPENDENT of the worker-writable signal (mirrors reclaim codex-M3:
    # corroborate the marker against a control-plane/spawn artifact, never trust it alone).
    wtinfo = _reclaim._read_json(ack / f"{task}.worktree")
    base_sha = wtinfo.get("base_sha") if isinstance(wtinfo, dict) else None
    if not _is_sha(base_sha):
        return _refuse(
            "base-anchor-missing",
            "ack/<task>.worktree base_sha missing/malformed — can't prove a non-trivial "
            "advance (P0-2 fail-safe)",
        )
    if merge_sha == base_sha:  # P0-2: empty/just-spawned branch is vacuously an ancestor
        return _refuse(
            "vacuous-no-advance",
            f"merge_sha == spawn base {base_sha[:8]} — branch never advanced (vacuous-ancestor)",
        )

    # PRIMARY lower bound (reclaim parity): bind merge_sha to THIS task's OWN recorded
    # closing commit, NOT the shared spawn base. The base-only bound let any commit between
    # base and the integration head through (FORGE D: point merge_sha at another task's
    # already-merged commit). Mirror reclaim._pinned_sha (old_ready.commit_hash >
    # head.json.head_sha — the worker's own delivery record, never the abandon marker /
    # never a live branch read) and require strict equality. Unresolvable ⇒ REFUSE (no
    # independent delivery record) — NEVER fall back to the shared base (the FORGE D root).
    pinned, pinned_src = _reclaim._pinned_sha(cfg, project, task)
    if not _is_sha(pinned):
        return _refuse(
            "pinned-unresolvable",
            "no recorded closing head SHA for this task (ack/<task>.old_ready commit_hash "
            "or ack/<task>.head.json head_sha) — can't prove merge_sha is THIS task's own "
            "delivery; REFUSE rather than fall back to the shared spawn base",
        )
    if merge_sha != pinned:
        return _refuse(
            "merge-sha-not-pinned",
            f"merge_sha {merge_sha[:8]} != this task's pinned closing commit "
            f"{pinned[:8]} ({pinned_src}) — not this task's own delivery (FORGE D)",
        )
    return _LocalOK(merge_sha=merge_sha, base_sha=base_sha, nonce=nonce, pinned=pinned)


def _corroborate_local_git_terminal(
    cfg: _config.Config, project: str, task: str
) -> GateDecision | _LocalOK:
    """The git-terminal LOCAL half: prove this task is closeable from its OWN delivery record
    ALONE — NO ``audit_discharged`` signal is read. ``merge_sha`` is DERIVED from
    ``reclaim._pinned_sha`` (this task's recorded closing commit), which is exactly the SHA the
    signal path binds ``merge_sha`` to — so requiring "pinned is a real ancestor of origin/main"
    (proved in ``_corroborate_git``) is equivalent to "merged", and "merged" (red-line #3:
    a merge to main needs a GREEN pre-push audit-check; a worker cannot self-merge) is the
    git-terminal stand-in for the coordinator's explicit GREEN assertion. Unresolvable pinned
    ⇒ REFUSE (NEVER fall back to the shared base — the FORGE D root). The shared local checks
    then run with ``expected_nonce=None`` (no signal nonce to cross-check); ``merge_sha ==
    pinned`` is tautological on this path but still enforced by the shared helper.

    Proving the merge was THIS task's is a SEPARATE predicate that runs last — see
    ``gate_task_git_terminal``.
    """
    pinned, _src = _reclaim._pinned_sha(cfg, project, task)
    if not _is_sha(pinned):
        return _refuse(
            "pinned-unresolvable",
            "no recorded closing head SHA for this task (ack/<task>.old_ready commit_hash "
            "or ack/<task>.head.json head_sha) — can't prove merge_sha is THIS task's own "
            "delivery; REFUSE rather than fall back to the shared spawn base",
        )
    return _corroborate_local_shared(cfg, project, task, pinned, expected_nonce=None)


# ─── predicate 2 (git half) + 4: ancestry + live-head drift + dirty ──────────


def _corroborate_git(
    cfg: _config.Config,
    project: str,
    task: str,
    local: _LocalOK,
    *,
    require_attribution: bool = False,
) -> GateDecision:
    """The NETWORK half: in-section fetch + non-trivial ancestry + the live-worktree
    drift / dirty cross-checks (mirror reclaim ``_evaluate_merged``). Returns the final
    ``close_ok`` decision or a FAIL-SAFE refusal.

    ``require_attribution`` adds predicate 6 (merge attribution — see ``gate_task_git_terminal``).
    It defaults to False so the SIGNAL path is byte-unchanged: an ``audit_discharged`` signal is
    per-task and coordinator-asserted, so it already carries the attribution the git-terminal path
    must reconstruct. The check lives here because this is where ``repo`` and the freshly fetched
    integration head are already resolved — and it runs LAST, after ``not-merged``, so a
    bound-but-unmerged window keeps reporting the accurate "just waiting for the coordinator".
    """
    ack = cfg.ack_dir(project)
    merge_sha, base_sha = local.merge_sha, local.base_sha

    repo: Path | None = cfg.workspace_root / project
    if not _worktree.is_git_repo(repo):
        wt = _worktree.worktree_path(cfg, project, task)
        repo = wt if _worktree.is_git_repo(wt) else None
    if repo is None:
        return _refuse("repo-unresolvable", "neither main repo nor worktree is a git repo (fail-safe)")

    int_branch = _worktree.resolve_integration_branch(repo, cfg, allow_network=False)
    if not int_branch:
        return _refuse("int-branch-unresolvable", "integration branch unresolvable (fail-safe)")
    remote = _reclaim._resolve_canonical_remote(cfg, repo, int_branch)
    if not remote:
        return _refuse("remote-unresolvable", "canonical remote unresolvable (fail-safe)")

    # In-section fetch with an EXPLICIT refspec so the tracking ref we read IS the one this
    # fetch updated (mirror reclaim C1 / codex M1). git unreachable ⇒ predicate 5 fail-safe.
    tracking = f"refs/remotes/{remote}/{int_branch}"
    rc, _, err = _worktree._git(
        ["fetch", remote, f"+refs/heads/{int_branch}:{tracking}"], repo, timeout=30.0
    )
    if rc != 0:
        return _refuse(
            "ref-fetch-failed", f"git fetch failed: {err[:120]} (git unreachable → don't close)"
        )
    canon = _worktree.head_sha_of_ref(repo, tracking)
    if not canon:
        return _refuse("int-head-unresolvable", f"{tracking} unresolvable after fetch")

    # P0-2: merge_sha must DESCEND from the spawn base (a real branch advance) — rejects a
    # forged ``merge_sha`` pointing at some arbitrary OLD commit already on the branch.
    if not _worktree.is_ancestor(repo, base_sha, merge_sha):
        return _refuse(
            "base-not-ancestor-of-merge",
            f"spawn base {base_sha[:8]} is not an ancestor of merge_sha {merge_sha[:8]} "
            "(not a real advance)",
        )
    # P0-1(ii) + FORGE E: merge_sha (== this task's pinned closing commit, bound in
    # _corroborate_local) must be a real ancestor of the integration branch (= merged).
    # This runs UNCONDITIONALLY, BEFORE the worktree-existence branch below — so the
    # worktree-gone/``reclaim_done`` path can NEVER skip the merged re-verification (the
    # marker is never terminal proof alone; git re-proves merged — mirrors reclaim).
    if not _worktree.is_ancestor(repo, merge_sha, canon):
        return _refuse(
            "not-merged",
            f"merge_sha {merge_sha[:8]} not an ancestor of {remote}/{int_branch} — NOT merged",
        )

    # STRONG anti-forge cross-check against terminal REALITY (mirror reclaim codex-M2):
    # the recorded SHA is worker-reported evidence; bind it to the worktree's ACTUAL HEAD.
    wt = _worktree.worktree_path(cfg, project, task)
    if _worktree.is_git_repo(wt):
        live = _worktree.head_sha(wt)
        if live != merge_sha:
            return _refuse(
                "worktree-live-head-drift",
                f"live worktree HEAD {str(live)[:8]} != merge_sha {merge_sha[:8]} "
                "(recorded SHA is not the worktree's real head — forge/drift)",
            )
        # predicate 4: dirty (data-level defense-in-depth; engine-injected links discounted
        # exactly like reclaim's dirty gate). The close tool ALSO blocks on the save prompt.
        if _worktree.is_dirty(wt, ignore=_worktree._link_names(cfg) | {".handoff-abandoned.json"}):
            return _refuse("dirty", "worktree has uncommitted/untracked changes — NEVER close")
    else:
        # Worktree GONE → require the §6c reclaim to have already VERIFIED merged + removed
        # it (the terminal proof). No reclaim_done ⇒ anomalous removal ⇒ fail-safe. The
        # reclaim_done marker is NOT itself terminal authority (FORGE E: forge it to skip
        # the live-head check) — the merged re-verification above (pinned ancestor of the
        # integration head) already ran unconditionally and refuses an unmerged commit.
        if not (ack / f"{task}.reclaim_done").exists():
            return _refuse(
                "worktree-gone-no-reclaim-proof",
                "worktree removed but no ack/<task>.reclaim_done — can't confirm terminal (fail-safe)",
            )

    # predicate 6 (git-terminal path only): prove the merge that put merge_sha on the integration
    # branch was THIS task's — the graph cannot say (see gate_task_git_terminal). LAST, so that
    # every refusal above keeps its own, more specific reason.
    if require_attribution:
        attribution = _merge_linkage.verify_attribution(
            cfg, task, merge_sha, repo=repo, int_branch=int_branch
        )
        if not attribution.ok:
            return _refuse(attribution.reason, attribution.detail)

    return GateDecision(
        close_ok=True,
        reason=CLOSE_OK,
        nonce=local.nonce,
        evidence={
            "merge_sha": merge_sha,
            "pinned_sha": local.pinned,
            "base_sha": base_sha,
            "canonical_int_sha": canon,
        },
    )


# ─── predicate 3: not in-flight (idle + settled kind) ────────────────────────


def _last_conv_kind_and_idle(path: Path, now_epoch: float) -> tuple[str, int]:
    """Last CONVERSATION entry's semantic kind + its idle seconds (mirrors the canonical
    ``supervisor-monitor/last_entry_kind.py`` — vendored here so the gate is self-contained
    + pytest-testable). Skips metadata entries (ai-title/system/…) which pollute file mtime;
    keys idle off the conversation entry's own timestamp. ``-1`` idle when no timestamp."""
    last_conv: dict | None = None
    try:
        with path.open(encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    o = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(o, dict) and o.get("type") in ("assistant", "user"):
                    last_conv = o  # skip metadata: only conversation entries count
    except OSError:
        return "none", -1
    if not isinstance(last_conv, dict):
        return "none", -1
    t = last_conv.get("type")
    msg = last_conv.get("message")
    m = msg if isinstance(msg, dict) else {}
    c = m.get("content")
    if t == "user" and isinstance(c, list) and any(
        isinstance(x, dict) and x.get("type") == "tool_result" for x in c
    ):
        kind = "dangling_tool_result"
    elif t == "assistant" and isinstance(c, list) and any(
        isinstance(x, dict) and x.get("type") == "tool_use" for x in c
    ):
        names = [
            (x.get("name") or "")
            for x in c
            if isinstance(x, dict) and x.get("type") == "tool_use"
        ]
        kind = (
            "blocked_on_question"
            if any("askuserquestion" in (n or "").lower() for n in names)
            else "running_tool"
        )
    elif t == "assistant":
        kind = "assistant_turn"
    else:
        kind = "other"
    idle = -1
    ts = last_conv.get("timestamp")
    if ts:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            idle = int(now_epoch - dt.timestamp())
        except (ValueError, TypeError):
            idle = -1
    return kind, idle


def _evaluate_idle(
    cfg: _config.Config,
    project: str,
    task: str,
    idle_threshold_sec: float,
    now_epoch: float,
    projects_root: Path,
) -> GateDecision | None:
    """P0-3: returns a FAIL-SAFE refusal when the window is in-flight / not idle-enough /
    unmapped / unreadable, else ``None`` (the idle predicate passes)."""
    try:
        wt = _worktree.worktree_path(cfg, project, task)
        tdir = projects_root / _reclaim.transcript_project_dir_name(wt)
        if not tdir.is_dir():
            # unmapped / no transcript dir → the probe's idle_long fail-OPENs here; we do NOT.
            return _refuse("transcript-dir-missing", f"no transcript dir {tdir} (unmapped → fail-safe)")
        jsonls = list(tdir.glob("*.jsonl"))
        if not jsonls:
            return _refuse("transcript-absent", "no *.jsonl transcript (fail-safe)")
        newest = max(jsonls, key=lambda p: p.stat().st_mtime)
        kind, conv_idle = _last_conv_kind_and_idle(newest, now_epoch)
    except OSError as e:
        return _refuse("idle-probe-error", f"transcript probe error: {e} (fail-safe)")
    if kind != SETTLED_KIND:
        return _refuse(f"in-flight:{kind}", f"last conversation kind {kind!r} is not settled")
    if conv_idle < 0:
        return _refuse("idle-unknown", "conv_idle unresolvable (no timestamp) — fail-safe")
    if conv_idle < idle_threshold_sec:
        return _refuse("not-idle-enough", f"conv_idle {conv_idle}s < threshold {int(idle_threshold_sec)}s")
    return None


# ─── the gate ────────────────────────────────────────────────────────────────


def gate_task(
    cfg: _config.Config,
    project: str,
    task: str,
    *,
    idle_threshold_sec: float = DEFAULT_IDLE_THRESHOLD_SEC,
    now_epoch: float | None = None,
    projects_root: Path | None = None,
) -> GateDecision:
    """Run the full 5-predicate fail-safe gate for ONE worker window.

    ``close_ok`` is True ⟺ EVERY predicate holds. Order is cheapest-first (local signal
    + identity, then the local idle probe, then the network git corroboration) — but the
    ANSWER is order-independent: any single predicate failing is a refusal. ANY unexpected
    exception is caught and turned into a refusal (predicate 5: never close on uncertainty).
    """
    if now_epoch is None:
        now_epoch = time.time()
    if projects_root is None:
        projects_root = Path.home() / ".claude" / "projects"
    try:
        local = _corroborate_local(cfg, project, task)
        if isinstance(local, GateDecision):  # a local refusal
            return local
        idle_refusal = _evaluate_idle(cfg, project, task, idle_threshold_sec, now_epoch, projects_root)
        if idle_refusal is not None:
            return idle_refusal
        return _corroborate_git(cfg, project, task, local)
    except Exception as e:  # ultimate fail-safe (predicate 5)
        return _refuse("gate-exception", f"unexpected gate error: {type(e).__name__}: {e}")


# ─── the git-terminal gate (signal-free: seed from the OPEN window, not a discharge) ──


def gate_task_git_terminal(
    cfg: _config.Config,
    project: str,
    task: str,
    *,
    idle_threshold_sec: float = DEFAULT_IDLE_THRESHOLD_SEC,
    now_epoch: float | None = None,
    projects_root: Path | None = None,
) -> GateDecision:
    """Run the full fail-safe gate WITHOUT a discharge signal — the git-terminal path.

    Same skeleton as ``gate_task`` (cheapest-first + ultimate try/except fail-safe), EXCEPT the
    local half is ``_corroborate_local_git_terminal`` (derive ``merge_sha`` from this task's pinned
    delivery record instead of reading ``ack/<task>.audit_discharged``), and ``_corroborate_git``
    additionally enforces predicate 6 (below). The idle probe (``_evaluate_idle``) is reused
    unchanged. So the 5 shared fail-safe predicates apply — worker-not-coordinator,
    pinned-bound-and-merged (= a real ancestor of ``origin/<int>``), not-in-flight, not-dirty, and
    any exception ⇒ DON'T close — PLUS attribution. Abandoned work (a pinned commit that is NOT an
    ancestor of the integration head) is REFUSED ``not-merged``.

    This exists because the discharge signal is only ever written by a coordinator manually
    running ``handoff audit-discharge`` — which almost never happens, so the signal-driven
    auto-close is INERT in practice. Seeding the gate from the open worker window's own
    already-merged delivery makes auto-close actually self-trigger.

    🔴 predicate 6 — MERGE ATTRIBUTION (codex [R1] vs p84 Leg-1)
    ------------------------------------------------------------
    "pinned is an ancestor of ``origin/<int>``" proves a merge passed the GREEN pre-push
    audit-check — but only that **SOME** task's did, never that **THIS** task's did. Worker B
    can point ``handoff/B`` at task A's un-merged ``CA`` *after* A legitimately recorded it; the
    coordinator then reviews **B's** task context and merges ``handoff/B``; task A's every other
    predicate still holds and A closes having never been audited as A. The same happens with no
    misbehaviour at all whenever B is simply *stacked* on A: merging B carries ``CA`` to main.

    That question CANNOT be answered from the commit graph: with both refs at ``CA``,
    ``git merge handoff/A`` and ``git merge handoff/B`` produce identical graphs, and a
    fast-forward merge leaves no merge commit to inspect at all. It is answered instead from the
    branch NAME the coordinator's own merge wrote to the integration branch's REFLOG, read here at
    close time (``merge_linkage.verify_attribution``) — no hook, no ledger, no per-project install,
    which is what lets this work in every project rather than only the one this repo's install.sh
    touches. No naming entry ⇒ REFUSE — a MISSED close, the safe direction. Attribution ALSO
    requires that merge to still stand: the reflog is the branch's tip over time, so a merge the
    coordinator later ``reset`` away stops vouching (``merge-attribution-abandoned``). That is not
    hypothetical — this repo's own live reflog holds 3 such merges.

    It runs LAST, after ``_corroborate_git``, deliberately: a bound-but-not-yet-merged window
    must keep reporting ``not-merged`` (the accurate "just waiting for the coordinator" state)
    rather than an attribution refusal that reads like a fault. It also asks ONLY about the
    coordinator's past actions, never about the present shape of any branch — so a worker moving
    its own branch can never retroactively void A's attribution (the p84 trap: a close-time
    reachability re-check would let B's later branch move hang A's window forever).

    The SIGNAL path (``gate_task``) deliberately does NOT get this predicate: an
    ``audit_discharged`` signal is per-task and coordinator-asserted, so it already carries the
    attribution this path must reconstruct. That path's behavior is byte-unchanged.
    """
    if now_epoch is None:
        now_epoch = time.time()
    if projects_root is None:
        projects_root = Path.home() / ".claude" / "projects"
    try:
        local = _corroborate_local_git_terminal(cfg, project, task)
        if isinstance(local, GateDecision):  # a local refusal
            return local
        idle_refusal = _evaluate_idle(cfg, project, task, idle_threshold_sec, now_epoch, projects_root)
        if idle_refusal is not None:
            return idle_refusal
        return _corroborate_git(cfg, project, task, local, require_attribution=True)
    except Exception as e:  # ultimate fail-safe (predicate 5)
        return _refuse("gate-exception", f"unexpected gate error: {type(e).__name__}: {e}")


def reconcile_open_worker_windows(
    cfg: _config.Config,
    project: str,
    windows: list[dict],
    parse_title,
    *,
    idle_threshold_sec: float = DEFAULT_IDLE_THRESHOLD_SEC,
    now_epoch: float | None = None,
    projects_root: Path | None = None,
) -> list[GateDecision]:
    """PURE decision pass over the OPEN windows (injected ``windows`` + ``parse_title``; ZERO
    winlist/close I/O of its own — that belongs to the driver). For every window whose title
    parses to THIS project's worker (non-coordinator, non-empty task id), run
    ``gate_task_git_terminal``; collect ONLY the ``close_ok`` decisions, each annotated with
    its ``task`` (so the driver can WID-bind via the existing ``resolve_wid`` without
    re-parsing). A window whose title has been fully AI-retitled (``parse_title`` yields no
    structured project/task identity) is SKIPPED — left for MANUAL close, the same fail-safe
    as today (winlist exposes only title/window_number/desktop, no workspace path). Each task
    is gated at most once (a duplicate parse can never produce a second close decision).
    """
    decisions: list[GateDecision] = []
    seen: set[str] = set()
    for w in windows:
        title = w.get("title", "") if isinstance(w, dict) else ""
        proj, tid, is_coord, _nonce = parse_title(title)
        if is_coord:
            continue  # never gate/close a coordinator window
        if proj != project or not tid:
            continue  # other project / AI-titled (no recoverable identity) → skip (manual)
        if tid in seen:
            continue
        seen.add(tid)
        d = gate_task_git_terminal(
            cfg, project, tid,
            idle_threshold_sec=idle_threshold_sec, now_epoch=now_epoch, projects_root=projects_root,
        )
        if d.close_ok:
            d.task = tid  # annotate for the driver's WID binding (resolve_wid needs the task)
            decisions.append(d)
    return decisions


def kill_switch_active(cfg: _config.Config, project: str) -> bool:
    """🔴 Emergency one-touch REVERSE fail-safe (no config edit): ``.worker-autoclose-off``
    fleet-wide (``$HANDOFF_HOME/.worker-autoclose-off``) or per-project
    (``$HANDOFF_HOME/<project>/.worker-autoclose-off``). Present ⇒ auto-close is force-OFF.
    This OUTRANKS the DEFAULT-ON of ``reconcile_enabled`` (and the driver's ``opt_in_enabled``,
    which delegates here) — a single touch stops the whole fleet instantly, regardless of any
    opt-in. SINGLE SOURCE OF TRUTH: the driver delegates to this so the two can never drift."""
    return (cfg.home / ".worker-autoclose-off").exists() or (
        cfg.home / project / ".worker-autoclose-off"
    ).exists()


def reconcile_enabled(cfg: _config.Config, project: str) -> bool:
    """``worker-autoclose-reconcile.enabled`` — DEFAULT-ON (owner 2026-07-08 立法「功能开发默认
    全项目(fleet)生效·实战检验」: ship full-fleet and verify in real-world use; do NOT gate the
    fleet-wide rollout behind a manual touch / "owner-gated" switch — that was a prior
    coordinator's conservative mis-attribution, never an owner decision). The git-terminal
    reconciler is enabled for EVERY project by default; only the ``.worker-autoclose-off``
    kill-switch (fleet or per-project) force-disables it — that REVERSE fail-safe OUTRANKS
    DEFAULT-ON (a one-touch emergency stop). The env ``HANDOFF_WORKER_AUTOCLOSE_RECONCILE=1`` and
    the ``worker-autoclose-reconcile.enabled`` sentinel files are retained as backward-compatible
    (now-redundant) explicit opt-ins — a project that previously touched one stays enabled — but
    are no longer REQUIRED."""
    if kill_switch_active(cfg, project):
        return False  # 🔴 kill-switch (reverse fail-safe) outranks DEFAULT-ON + any opt-in
    if os.environ.get("HANDOFF_WORKER_AUTOCLOSE_RECONCILE") == "1":
        return True
    if (cfg.home / "worker-autoclose-reconcile.enabled").exists():
        return True
    if (cfg.home / project / "worker-autoclose-reconcile.enabled").exists():
        return True
    return True  # DEFAULT-ON: owner 2026-07-08 立法「默认全项目生效」 (was DEFAULT-OFF)


def opt_in_enabled(cfg: _config.Config, project: str) -> bool:
    """``worker-autoclose.enabled`` — the EXECUTE-layer gate (does ``--execute`` really close
    windows?) — DEFAULT-ON (owner 2026-07-08 立法「功能开发默认全项目(fleet)生效·实战检验」).
    The execute capability is available for EVERY project by default; only the
    ``.worker-autoclose-off`` kill-switch (fleet or per-project) force-disables it — that
    REVERSE fail-safe OUTRANKS DEFAULT-ON (one-touch emergency stop). The env
    ``HANDOFF_WORKER_AUTOCLOSE_ENABLED=1`` and the ``worker-autoclose.enabled`` sentinel files
    are retained as backward-compatible (now-redundant) explicit opt-ins — a project that
    previously touched one stays enabled — but are no longer REQUIRED. Deliberately DISTINCT
    from the v4 coordinator-autoclose ``autoclose.enabled`` switch (which stays OFF). SINGLE
    SOURCE OF TRUTH: the runtime driver's ``opt_in_enabled`` delegates here (no drift)."""
    if kill_switch_active(cfg, project):
        return False  # 🔴 kill-switch (reverse fail-safe) outranks DEFAULT-ON + any opt-in
    if os.environ.get("HANDOFF_WORKER_AUTOCLOSE_ENABLED") == "1":
        return True
    if (cfg.home / "worker-autoclose.enabled").exists():
        return True
    if (cfg.home / project / "worker-autoclose.enabled").exists():
        return True
    return True  # DEFAULT-ON: owner 2026-07-08 立法「默认全项目生效」 (was DEFAULT-OFF)
