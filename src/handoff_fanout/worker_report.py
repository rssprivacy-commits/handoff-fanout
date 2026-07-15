"""``handoff worker-report`` — the worker's delivery report + its DELIVERY BINDING.

🔴🔴 SAFETY-CRITICAL (the RECORD side of auto-close). This is the ONLY channel by which a
worker can create the ``ack/<task>.head.json`` binding that ``reclaim._pinned_sha`` feeds to
``autoclose_gate.gate_task_git_terminal``. A wrong binding ⇒ a window auto-closes whose work
was never delivered or never audited. The supreme rule is the gate's own: **宁可漏关，绝不误关**
— ANY uncertainty (git unreachable, unparseable artifact, ANY exception) ⇒ record NOTHING. No
``head.json`` ⇒ the gate refuses ``pinned-unresolvable`` ⇒ the window simply stays open for a
manual close. Refusing to record is ALWAYS the safe outcome; it is a normal, expected result,
not an error.

Why this command exists (p84 live diagnosis)
--------------------------------------------
``reclaim._pinned_sha`` resolves from exactly two sources:

  1. ``ack/<task>.old_ready`` ``commit_hash`` — written by the ENGINE at session dump. A worker
     is forbidden to self-dump / self-spawn (§6b red-lines), so it STRUCTURALLY never gets one.
  2. ``ack/<task>.head.json`` ``head_sha`` — written by a MANUAL ``handoff worktree record-head``.

So a worker's pinned record depended 100% on the coordinator remembering a manual step, and one
miss hung that window forever. Live evidence: ``hf-model-actuator`` delivered ``ccc92ab`` (already
on origin/main = already past the pre-push dual-brain gate = already audited) and its window still
hung 9 days — the gate's sole refusal was ``pinned-unresolvable``. This command binds the delivery
record to a step the worker ALREADY must perform (the ``worker_reported`` sentinel), dropping the
coordinator's ceremony count to ZERO. ``record-head`` remains for the coordinator's own §6c uses.

The core invariant (why "merged" is a NON-FORGEABLE proof of "audited")
----------------------------------------------------------------------
A SHA that is **not on** ``origin/<int>`` when it is RECORDED, but **is on** it when the window is
gated, can only have made that jump via *the coordinator merging it and pushing* — which requires a
GREEN pre-push audit-check (red-line #3). A worker cannot push to the integration branch, so it
cannot fake the jump. That is what turns "this work was audited" from a *claim* (forgeable) into a
*git state transition* (not forgeable) — and it is why BOTH record-time gates below are load-bearing
rather than decorative.

The two RECORD-TIME gates
-------------------------
**闸 A — the HEAD must not already be on the integration branch** (``already-on-integration``).
  Treats the v1 design's fatal hole, which was REFUSED by codex [R2] and reproduced by hand in an
  isolated repo before this was written: a worker that did **nothing but ``git rebase origin/main``**
  (an everyday, non-malicious sync) leaves a HEAD that defeats *all four* of the gate's remaining
  predicates — ``vacuous-no-advance`` (HEAD != base after a rebase), ``is_ancestor(base, HEAD)``
  (reads as a real advance), ``is_ancestor(HEAD, origin/main)`` (reads as already-merged) and
  not-dirty (the tree is clean) — and would close a ZERO-delivery window. If the HEAD is already on
  the integration branch it is not a delivery, it *is* main; refuse.
  🔴 DO NOT "fix" this by deriving pinned from the live worktree HEAD at close time (design v1) —
  that is precisely the hole this gate exists to plug.

**闸 B — the HEAD must not be reachable from any OTHER task's branch** (``cross-task-reachable``).
  Treats codex v2 [R2]: 闸 A alone proves "this SHA is not on main *yet*", NOT "this SHA belongs to
  *this task*". Worker B could point its HEAD at task A's un-merged commit ``CA`` and record it
  (``CA`` is not on main → 闸 A passes); when the coordinator later audits and merges **task A**,
  task B's window — zero delivery, never audited — would auto-close. The gate's ``live-head-drift`` /
  ``dirty`` / ``vacuous`` predicates all miss this (B's live HEAD really *is* ``CA``).

  🔴🔴 闸 B is evaluated at RECORD time ONLY and is NEVER re-checked at close time (a p84 repro
  walked into this): branch refs are MUTABLE, so re-checking at close time would let "B resets its
  own branch onto ``CA``" RETROACTIVELY invalidate task A's perfectly legitimate record — and A's
  window could then never close. Snapshot at record time; the record is not re-litigated later.

  Own-branch exclusion uses the CANONICAL ``worktree.branch_name(cfg, task)`` and NEVER the live
  branch: excluding "whatever branch the worktree happens to be on" would let worker B
  ``git checkout handoff/A`` and thereby exclude the very branch that proves the theft.

🔴 Honest residual risk (do NOT paper over this)
-----------------------------------------------
This is NOT a cryptographic guarantee. ``ack/`` is worker-writable, workers and the coordinator run
under the SAME uid, and ``record-head`` carries no coordinator-only constraint — so **no real
privilege boundary exists here**. These gates close the realistic ACCIDENT surface (rebase-only
sync; cross-task SHA borrowing). They do NOT stop deliberate sabotage (e.g. deleting
``handoff/A`` first, then borrowing its commit). That gap is **inherent to the system and predates
this command** (today's ``gate_task_git_terminal`` carries the identical hole); this module neither
widens nor closes it. Actually closing it needs a separate uid / privilege boundary — a separate
project for the owner to schedule.

The close-time half of this contract (and the coordinator SOP that no longer needs a manual
``record-head`` for workers) is ``autoclose_gate.py`` + ``docs/req3-autoclose-worker-windows.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

from handoff_fanout import atomic
from handoff_fanout import codex_audit as _codex_audit
from handoff_fanout import config as _config
from handoff_fanout import reclaim as _reclaim
from handoff_fanout import worktree as _worktree

BIND_OK = "ok"

_GIT_SHA_RE = _codex_audit._GIT_SHA_RE  # 7-40 lowercase hex
_FETCH_TIMEOUT_SEC = 30.0  # mirrors reclaim._evaluate_merged / autoclose_gate._corroborate_git


@dataclass
class BindingVerdict:
    """The record-time verdict for ONE task's delivery binding. ``ok`` is True only when BOTH
    record-time gates hold; otherwise it is a FAIL-SAFE refusal carrying a machine ``reason``
    (a refusal means "record nothing", never "error")."""

    ok: bool
    reason: str  # BIND_OK when ok, else a machine refusal token
    detail: str = ""
    head_sha: str | None = None
    evidence: dict = field(default_factory=dict)


def _refuse(reason: str, detail: str = "") -> BindingVerdict:
    return BindingVerdict(ok=False, reason=reason, detail=detail)


def _is_sha(v: object) -> TypeGuard[str]:
    return isinstance(v, str) and bool(_GIT_SHA_RE.match(v))


def _ancestor_rc(repo: Path, ancestor: str, descendant: str) -> int:
    """``merge-base --is-ancestor`` rc TRIAGE: 0 = ancestor, 1 = NOT an ancestor, else = ERROR.

    🔴 Deliberately NOT ``worktree.is_ancestor``: that helper collapses "not an ancestor" and
    "git blew up" into the same ``False``. Here the two must diverge — a git ERROR has to REFUSE
    the record while a genuine ``False`` has to ACCEPT it, so reusing ``is_ancestor`` would fail
    OPEN (an unreadable repo / bad object would read as "not on the integration branch", silently
    passing 闸 A). rc contract verified against git 2.50: 0 / 1 / 128 (bad object).
    """
    rc, _out, _err = _worktree._git(["merge-base", "--is-ancestor", ancestor, descendant], repo)
    return rc


def _ref_branch_name(refname: str) -> str | None:
    """``refs/heads/handoff/x`` → ``handoff/x``; ``refs/remotes/origin/handoff/x`` → ``handoff/x``.

    None ⇒ unparseable (the caller must fail-safe: an unattributable ref can't be proved to be
    this task's own).
    """
    if refname.startswith("refs/heads/"):
        return refname[len("refs/heads/") :] or None
    if refname.startswith("refs/remotes/"):
        _remote, sep, branch = refname[len("refs/remotes/") :].partition("/")
        return branch if sep and branch else None
    return None


@dataclass
class _IntSnapshot:
    """闸 A's carry value: what the integration branch WAS at the instant of the record."""

    ref: str  # refs/remotes/<remote>/<int>
    sha: str


def _gate_a_not_on_integration(
    cfg: _config.Config, wt: Path, head: str
) -> BindingVerdict | _IntSnapshot:
    """闸 A. Returns the integration-branch snapshot (for the record) or a FAIL-SAFE refusal.

    The in-section fetch uses an EXPLICIT refspec so the tracking ref read back is THE ref this
    fetch just updated (mirrors ``reclaim._evaluate_merged`` / ``autoclose_gate._corroborate_git``).
    A stale view of the integration branch is the DANGEROUS direction here — it could hide the fact
    that ``head`` is already merged — so an unfetchable remote refuses rather than falling back to
    whatever the local tracking ref happens to say.
    """
    int_branch = _worktree.resolve_integration_branch(wt, cfg, allow_network=False)
    if not int_branch:
        return _refuse("int-branch-unresolvable", "integration branch unresolvable (fail-safe)")
    remote = _reclaim._resolve_canonical_remote(cfg, wt, int_branch)
    if not remote:
        return _refuse(
            "remote-unresolvable",
            f"canonical remote unresolvable (config canonical_remote > branch.{int_branch}.remote "
            "> origin all failed) — fail-safe",
        )
    tracking = f"refs/remotes/{remote}/{int_branch}"
    rc, _out, err = _worktree._git(
        ["fetch", remote, f"+refs/heads/{int_branch}:{tracking}"], wt, timeout=_FETCH_TIMEOUT_SEC
    )
    if rc != 0:
        return _refuse(
            "ref-fetch-failed",
            f"git fetch failed: {err[:120]} — can't prove HEAD is not ALREADY on "
            f"{remote}/{int_branch} (fail-safe)",
        )
    canon = _worktree.head_sha_of_ref(wt, tracking)
    if not _is_sha(canon):
        return _refuse("int-head-unresolvable", f"{tracking} unresolvable after fetch (fail-safe)")
    rc = _ancestor_rc(wt, head, canon)
    if rc == 0:
        return _refuse(
            "already-on-integration",
            f"HEAD {head[:8]} is already an ancestor of {remote}/{int_branch} {canon[:8]} — that is "
            "not a delivery, that IS the integration branch (a rebase-only sync would otherwise "
            "defeat every close-time predicate and close a zero-delivery window)",
        )
    if rc != 1:  # 128 = bad object / broken repo — NEVER read an error as "not on main"
        return _refuse(
            "ancestry-probe-failed",
            f"`merge-base --is-ancestor {head[:8]} {canon[:8]}` rc={rc} (neither ancestor nor "
            "not-ancestor) — can't decide, fail-safe",
        )
    return _IntSnapshot(ref=tracking, sha=canon)


def _gate_b_not_cross_task(
    cfg: _config.Config, wt: Path, task: str, head: str
) -> BindingVerdict | None:
    """闸 B. Returns a FAIL-SAFE refusal, or None when the attribution snapshot holds.

    ``for-each-ref --contains <head>`` answers "which task branches is ``head`` reachable from?" in
    ONE call (a ref "contains" a commit ⟺ the commit is an ancestor of the ref). Both local
    ``refs/heads/<prefix>*`` and remote ``refs/remotes/*/<prefix>*`` task branches are scanned:
    pushed worker branches DO exist in this repo chain, so a local-only scan would miss a commit
    whose only surviving task-branch home is a remote ref.
    """
    own = _worktree.branch_name(cfg, task)  # CANONICAL name — never the live branch (see module doc)
    prefix = cfg.worktree_branch_prefix
    rc, out, err = _worktree._git(
        [
            "for-each-ref",
            f"--contains={head}",
            "--format=%(refname)",
            f"refs/heads/{prefix}*",
            f"refs/remotes/*/{prefix}*",
        ],
        wt,
    )
    if rc != 0:
        return _refuse(
            "attribution-probe-failed",
            f"`git for-each-ref --contains` rc={rc}: {err[:120]} — can't prove this HEAD is THIS "
            "task's own delivery (fail-safe)",
        )
    foreign: list[str] = []
    for line in out.splitlines():
        ref = line.strip()
        if not ref:
            continue
        branch = _ref_branch_name(ref)
        if branch is None:
            return _refuse(
                "attribution-probe-failed",
                f"unparseable ref {ref!r} from for-each-ref — can't attribute it (fail-safe)",
            )
        if branch != own and branch not in foreign:
            foreign.append(branch)
    if foreign:
        shown = ", ".join(sorted(foreign)[:3])
        return _refuse(
            "cross-task-reachable",
            f"HEAD {head[:8]} is reachable from ANOTHER task's branch(es) [{shown}] — it is not "
            f"{own}'s own delivery; recording it would auto-close THIS window when the coordinator "
            "merges THAT task",
        )
    return None


def evaluate_binding(cfg: _config.Config, project: str, task: str) -> BindingVerdict:
    """The PURE record-time decision: may this worktree's HEAD be recorded as this task's delivery?

    Every git command runs in the WORKTREE — the one repo in which ``head`` provably exists (it was
    just read from there). Resolving some other repo and probing ``head`` inside it would make a
    "bad object" error indistinguishable from a legitimate "not an ancestor" answer.

    Gate order follows the design SOT (闸 A then 闸 B) for the clearest refusal message; the ANSWER
    is order-independent (any single gate refusing ⇒ record nothing).
    """
    wt = _worktree.worktree_path(cfg, project, task)
    if not _worktree.is_git_repo(wt):
        return _refuse(
            "worktree-not-git",
            f"{wt} is not a git worktree — no delivery commit to bind (a non-worktree session "
            "records no binding; its sentinel is still written)",
        )
    head = _worktree.head_sha(wt)
    if not _is_sha(head):
        return _refuse("head-unresolvable", f"cannot resolve HEAD in {wt} (fail-safe)")

    # The spawn-time base anchor: written BEFORE the worker ran, independent of anything the worker
    # can write. Missing ⇒ refuse — the close gate would refuse `base-anchor-missing` anyway, so a
    # record here could only ever be a lie with no upside.
    wtinfo = _reclaim._read_json(cfg.ack_dir(project) / f"{task}.worktree")
    base = wtinfo.get("base_sha") if isinstance(wtinfo, dict) else None
    if not _is_sha(base):
        return _refuse(
            "base-anchor-missing",
            "ack/<task>.worktree base_sha missing/malformed — can't prove a non-trivial advance "
            "(fail-safe; the close gate refuses on this too)",
        )
    if head == base:
        return _refuse(
            "vacuous-no-advance",
            f"HEAD == spawn base {base[:8]} — the branch never advanced, nothing was delivered",
        )

    gate_a = _gate_a_not_on_integration(cfg, wt, head)
    if isinstance(gate_a, BindingVerdict):
        return gate_a

    gate_b = _gate_b_not_cross_task(cfg, wt, task, head)
    if gate_b is not None:
        return gate_b

    return BindingVerdict(
        ok=True,
        reason=BIND_OK,
        head_sha=head,
        # The record-time SNAPSHOT: what the integration branch looked like at the instant this
        # binding was judged. Never re-evaluated later — it is the forensic record of WHY the
        # gates passed (p84's diagnosis needed exactly this and had to reconstruct it by hand).
        evidence={
            "base_sha": base,
            "integration_ref": gate_a.ref,
            "integration_sha": gate_a.sha,
        },
    )


def main(argv: list[str] | None = None) -> int:
    """``handoff worker-report --task T --project P``.

    Writes the ``ack/<task>.worker_reported`` delivery sentinel UNCONDITIONALLY (that is the
    worker's actual §6b obligation and must never depend on git being reachable), then records the
    delivery binding only if ``evaluate_binding`` proves it. A refused binding is NOT an error:
    exit 0, the delivery is reported, and the window is simply left for a manual close.
    """
    ap = argparse.ArgumentParser(
        prog="handoff worker-report",
        description=(
            "Worker delivery report: write the ack/<task>.worker_reported sentinel and — when the "
            "record-time gates prove the worktree HEAD is this task's own not-yet-merged delivery — "
            "bind it as ack/<task>.head.json so the window can auto-close with zero coordinator "
            "ceremony. Replaces the manual `handoff worktree record-head` for workers."
        ),
    )
    ap.add_argument("--task", required=True)
    ap.add_argument("--project", required=True)
    args = ap.parse_args(argv)
    cfg = _config.load()
    if not _reclaim._SLUG_RE.match(args.project) or not _reclaim._SLUG_RE.match(args.task):
        print("❌ project/task must be kebab-case slugs", file=sys.stderr)
        return 2

    # ① the delivery sentinel — FIRST and unconditional (backward-compatible with the bare `touch`
    #    the briefs used to teach: same path, same empty-file semantics).
    ack = cfg.ack_dir(args.project)
    sentinel = ack / f"{args.task}.worker_reported"
    try:
        ack.mkdir(parents=True, exist_ok=True)
        sentinel.touch()
    except OSError as e:
        print(f"❌ cannot write the delivery sentinel {sentinel}: {e}", file=sys.stderr)
        return 1
    print(f"✅ delivery reported → {sentinel}")

    # ② the delivery binding — gated, best-effort, never fatal.
    try:
        verdict = evaluate_binding(cfg, args.project, args.task)
    except Exception as e:  # ultimate fail-safe: an unexpected error records NOTHING
        verdict = _refuse("binding-exception", f"{type(e).__name__}: {e}")
    if not verdict.ok:
        print(f"⚠️  未记账 (no delivery binding recorded): {verdict.reason} — {verdict.detail}")
        print("   → 本窗不会自动关闭（gate 将拒 pinned-unresolvable）；交中枢人工核验后关。")
        return 0

    record = {
        "task": args.task,
        "head_sha": verdict.head_sha,
        "recorded_at": _reclaim._now_iso(),
        "actor": _reclaim._actor(),
        "recorded_by": "worker-report",
        **verdict.evidence,
    }
    out = ack / f"{args.task}.head.json"
    try:
        atomic.atomic_replace(out, json.dumps(record, indent=2) + "\n")
    except OSError as e:
        print(f"⚠️  未记账: cannot write {out}: {e} — 交中枢人工核验后关窗。", file=sys.stderr)
        return 0
    print(f"✅ delivery bound → {out} (head {str(verdict.head_sha)[:8]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
