"""Merge attribution — WHICH task's branch the coordinator actually merged.

🔴🔴 SAFETY-CRITICAL (the ATTRIBUTION half of auto-close). Treats codex [R1] against p84 Leg-1:
the delivery binding proved "*a* task's merge passed the dual-brain gate", NOT "*THIS* task's
merge did". This module supplies the missing half, and the close gate refuses without it.

Why the commit graph CANNOT answer this (the information-theoretic core)
-----------------------------------------------------------------------
Worker B can point ``handoff/B`` at task A's un-merged commit ``CA`` (``git reset --hard CA``)
*after* A legitimately recorded it. The coordinator then reviews **B's** task context and merges
``handoff/B``. Task A's window sees: pinned ``CA`` is now on ``origin/main``, every other
predicate holds → A closes, having never been audited as A.

The trap is that ``git merge handoff/A`` and ``git merge handoff/B`` — when both refs point at
``CA`` — produce **byte-identical commit graphs** (same second parent, same tree, same history).
So NO close-time rule that reads only the graph can tell them apart. That is not an implementation
gap; it is an information-theoretic one, and it is why the obvious candidates all fail:

  * *merge-commit second-parent check* — the second parent IS ``CA`` either way. It also has a
    verified blind spot: real coordinator merges here are frequently **fast-forward** (live
    evidence: ``merge handoff/hf-model-actuator: Fast-forward`` landed ``ccc92ab`` on main with no
    merge commit at all), and searching the ancestry path for "the merge that brought pinned in"
    then returns an UNRELATED task's merge — attributing A's delivery to someone else's audit.
  * *audit-evidence range* — the coordinator auditing B reviews range ``…..CA`` (B's tip IS ``CA``),
    so the evidence's head equals A's pinned too. Identical, again.
  * *"the task's own branch tip still == pinned"* — true for A as well; it never contradicts.

The only fact that distinguishes them lives OUTSIDE the graph: the branch NAME the coordinator
named at merge time. git records exactly that, in the reflog, for every merge shape:

    merge handoff/wk-a: Merge made by the 'ort' strategy.
    merge handoff/wk-a: Fast-forward          ← the ff case the graph loses entirely

The reflog is written by the coordinator's own merge, is not derivable from the objects, and
survives a custom ``-m`` message (live evidence: 40/40 historical worker merges in this repo are
``merge handoff/<task>``; 0 went through ``FETCH_HEAD`` or a bare SHA). ``post-merge`` fires on
every one of those shapes (ff included), so it is the one place that can capture the name at the
instant it exists — before a later ``gc``/``reflog expire`` can drop it. This module persists that
capture into a durable per-task ledger; the close gate reads the ledger, never the reflog.

The attribution invariant
-------------------------
> A window may close only if the ledger holds a record that the coordinator merged **this task's
> CANONICAL branch** (``worktree.branch_name``) into the integration branch, at a tip EQUAL to
> this task's pinned delivery.

Under codex [R1]'s chain the coordinator merged ``handoff/B``, so ONLY B gets a record; A's ledger
stays empty and A's window REFUSES (``merge-attribution-unproven``) — a MISSED close, which is the
safe direction (宁可漏关，绝不误关). Stacked branches behave the same way: merging ``handoff/B``
(built atop A) never attributes A, so the parent's window waits for a human. Nothing about A's
already-written record is re-litigated — the p84 trap (a close-time re-check letting B's branch
move retroactively void A's record) is untouched, because attribution asks a question about the
COORDINATOR's action, not about the current shape of anyone's branch.

🔴 Honest residual risk (do NOT paper over this)
-----------------------------------------------
NOT a privilege boundary. Workers and the coordinator share one uid and ``$HANDOFF_HOME`` is
worker-writable, so a worker CAN forge a ledger line, exactly as it can forge ``head.json`` today.
What changes is the shape of the exposure, and only that: under codex [R1] a worker needed to do
NOTHING — it rode along on a merge the coordinator performed for someone else. Forging attribution
requires writing a deliberate lie. That is a narrower ACCIDENT surface, not a closed SABOTAGE one.
Genuinely closing it needs a separate uid / privilege boundary — a separate project.

Known gaps, all failing toward MISSED closes (never wrong ones):
  * merges the coordinator makes through ``FETCH_HEAD``/a bare SHA (the name is absent from the
    reflog), through a remote-tracking ref, or from a clone without this hook installed;
  * windows whose merge predates this ledger (no back-fill — a merge that already happened cannot
    be attributed after the fact without trusting the very graph that cannot answer).
Each yields no ledger record ⇒ the window stays open for a manual close.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from handoff_fanout import audit_evidence as _audit_evidence
from handoff_fanout import codex_audit as _codex_audit
from handoff_fanout import config as _config
from handoff_fanout import reclaim as _reclaim
from handoff_fanout import worktree as _worktree

ATTRIBUTION_OK = "ok"

_GIT_SHA_RE = _codex_audit._GIT_SHA_RE  # 7-40 lowercase hex


def _is_sha(v: object) -> TypeGuard[str]:
    return isinstance(v, str) and bool(_GIT_SHA_RE.match(v))

# ``merge <ref>: <result>`` — the ONE ref form. An octopus merge (``merge a b: …``) does not match
# and is therefore refused rather than half-attributed: ``\S+`` cannot span the space before ``b``.
_MERGE_SUBJECT_RE = re.compile(r"^merge (\S+): ")

_LEDGER_SUFFIX = ".merged.jsonl"


@dataclass
class AttributionVerdict:
    """Close-time verdict: did the COORDINATOR merge THIS task's branch at THIS pinned tip?"""

    ok: bool
    reason: str  # ATTRIBUTION_OK, else a machine refusal token
    detail: str = ""


def ledger_path(cfg: _config.Config, project: str, task: str) -> Path:
    return cfg.ack_dir(project) / f"{task}{_LEDGER_SUFFIX}"


def _merged_branch_from_reflog(repo: Path) -> str | None:
    """The branch NAME this just-completed merge named, per ``git reflog -1``.

    None ⇒ unattributable (``FETCH_HEAD``/bare-SHA/octopus/unreadable) ⇒ the caller records
    nothing, so the window stays open. Only ever called from ``post-merge``, when the newest
    reflog entry IS this merge.
    """
    rc, out, _err = _worktree._git(["reflog", "-1", "--format=%gs"], repo)
    if rc != 0:
        return None
    m = _MERGE_SUBJECT_RE.match(out.strip())
    return m.group(1) if m else None


def record_merge(cfg: _config.Config, repo: Path) -> AttributionVerdict:
    """``post-merge``: persist "the coordinator merged <task>'s branch at <tip>" — or nothing.

    FAIL-SAFE throughout: every unproven step returns a refusal and writes NOTHING. A refusal is
    the NORMAL outcome for the many merges that are not a worker delivery (``merge origin/main``,
    a merge on some other branch, …) and must never be treated as an error — the hook's contract
    is to never obstruct the coordinator's merge.
    """
    if not _worktree.is_git_repo(repo):
        return AttributionVerdict(False, "not-a-git-repo", f"{repo} is not a git repo")

    # Only merges INTO the integration branch attribute anything. A merge on any other branch —
    # including one a worker performs inside its own worktree, which shares this hook — must never
    # write a record (that would let a worker mint its own attribution with one `git merge`).
    int_branch = _worktree.resolve_integration_branch(repo, cfg, allow_network=False)
    if not int_branch:
        return AttributionVerdict(False, "int-branch-unresolvable", "integration branch unknown")
    rc, cur, _err = _worktree._git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    if rc != 0 or cur.strip() != int_branch:
        return AttributionVerdict(
            False, "not-on-integration-branch", f"HEAD is on {cur.strip()!r}, not {int_branch!r}"
        )

    ref = _merged_branch_from_reflog(repo)
    if not ref:
        return AttributionVerdict(
            False, "merge-ref-unattributable", "reflog names no single branch for this merge"
        )

    # CANONICAL local task branches only. A remote-tracking ref (``origin/handoff/x``) is refused
    # rather than parsed: the coordinator has never used that shape here (40/40 merges are local
    # ``handoff/<task>``), and refusing costs only a missed close.
    prefix = cfg.worktree_branch_prefix
    if not ref.startswith(prefix):
        return AttributionVerdict(False, "not-a-task-branch", f"merged {ref!r}, not a task branch")
    task = ref[len(prefix) :]
    if not task or not _reclaim._SLUG_RE.match(task):
        return AttributionVerdict(False, "task-slug-malformed", f"{task!r} from ref {ref!r}")

    rc, tip, _err = _worktree._git(["rev-parse", f"{ref}^{{commit}}"], repo)
    tip = tip.strip()
    if rc != 0 or not tip:
        return AttributionVerdict(False, "tip-unresolvable", f"cannot resolve {ref}")

    # The reflog states an INTENT; prove the merge actually landed that tip on the integration
    # branch before recording it as merged.
    if not _worktree.is_ancestor(repo, tip, "HEAD"):
        return AttributionVerdict(
            False, "tip-not-merged", f"{tip[:8]} is not an ancestor of {int_branch} HEAD"
        )

    # ``integration_head`` is what makes the record falsifiable later (an abandoned merge must stop
    # vouching — see verify_attribution), so a record without it would be worse than no record:
    # it would sit in the ledger forever, unusable. Refuse instead of writing a dud.
    rc, head, _err = _worktree._git(["rev-parse", "HEAD"], repo)
    head = head.strip()
    if rc != 0 or not _is_sha(head):
        return AttributionVerdict(False, "int-head-unresolvable", f"cannot resolve {int_branch} HEAD")

    record = {
        "task": task,
        "branch": ref,
        "merged_tip": tip,
        "integration_branch": int_branch,
        "integration_head": head,
        "merged_at": _reclaim._now_iso(),
        "actor": _reclaim._actor(),
        "recorded_by": "post-merge-hook",
    }
    path = ledger_path(cfg, _audit_evidence.derive_project(repo), task)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError as e:
        return AttributionVerdict(False, "ledger-write-failed", f"{path}: {e}")
    return AttributionVerdict(True, ATTRIBUTION_OK, f"{ref} @ {tip[:8]} → {int_branch}")


def verify_attribution(
    cfg: _config.Config, project: str, task: str, pinned: str, *, repo: Path, int_head: str
) -> AttributionVerdict:
    """Close-time: does the ledger prove the coordinator merged THIS task's branch at ``pinned``?

    Matches on the CANONICAL branch name — never on whatever branch the worktree happens to sit on,
    which a worker controls. Anything unproven (no ledger, no matching line, unreadable line, any
    error) REFUSES: a missed close is always the safe outcome.

    A matching line must ALSO still be live: its ``integration_head`` — the integration branch as
    this merge left it — must remain an ancestor of the current one. Without that check an ABANDONED
    merge would keep vouching forever, and that is reachable with nobody misbehaving: the
    coordinator merges A locally (attributed), hits a problem, ``reset``s it away and never pushes;
    later a task stacked on A is reviewed and merged, carrying ``CA`` to main; A's stale line plus
    "pinned is on main" would then close A, which no one ever audited as A. Requiring the merge
    itself to have survived collapses that back to a refusal.
    """
    path = ledger_path(cfg, project, task)
    if not path.is_file():
        return AttributionVerdict(
            False,
            "merge-attribution-unproven",
            f"no {path.name}: nothing records the coordinator merging this task's own branch — "
            "pinned being on the integration branch only proves SOME task's merge was audited, "
            "not THIS one's (codex [R1])",
        )
    canonical = _worktree.branch_name(cfg, task)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        return AttributionVerdict(False, "ledger-unreadable", f"{path}: {e}")
    abandoned = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # a corrupt line proves nothing; keep looking, never fail OPEN
        if not isinstance(rec, dict):
            continue
        if not (
            rec.get("task") == task
            and rec.get("branch") == canonical
            and rec.get("merged_tip") == pinned
        ):
            continue
        ih = rec.get("integration_head")
        if not _is_sha(ih) or not _worktree.is_ancestor(repo, ih, int_head):
            abandoned += 1  # that merge no longer stands (reset away / rewritten / unrecorded)
            continue
        return AttributionVerdict(
            True, ATTRIBUTION_OK, f"{canonical} merged at {pinned[:8]} ({rec.get('merged_at')})"
        )
    if abandoned:
        return AttributionVerdict(
            False,
            "merge-attribution-abandoned",
            f"{path.name} records {abandoned} merge(s) of {canonical} at pinned {pinned[:8]}, but "
            "none survives on the current integration branch — that merge was undone, so it "
            "vouches for nothing; this commit reached the branch some OTHER way",
        )
    return AttributionVerdict(
        False,
        "merge-attribution-unproven",
        f"{path.name} records no merge of {canonical} at pinned {pinned[:8]} — the coordinator "
        "merged some OTHER branch that carried this commit (codex [R1] cross-task mis-close)",
    )


def main(argv: list[str] | None = None) -> int:
    """``handoff record-merge --repo <repo>`` — the ``post-merge`` hook's writer.

    ALWAYS exit 0 on any attribution outcome (mirrors the hook's own never-obstruct contract):
    "this merge attributes nothing" is the normal case, not a failure. Only a usage error is 2.

    🔴 Run BY HAND it attributes whatever merge the reflog names LAST, which may be days old — the
    hook is simply the caller for which "last" means "just now". That record is not a lie (the
    reflog entry is the coordinator's own, and ``tip-not-merged`` re-proves the tip really is on the
    branch), so this doubles as the ONLY back-fill there is: a coordinator who wants a
    pre-ledger window attributed can re-run its merge, or run this immediately after one. It is
    strictly one-merge-at-a-time and never retroactive beyond the newest reflog entry — there is no
    bulk back-fill, and there cannot be one (reconstructing older attributions would mean trusting
    the commit graph, which provably cannot answer WHICH branch was merged). The printed
    ``✅ merge attributed → <branch> @ <tip>`` is what tells the caller what was actually recorded.
    """
    import argparse

    ap = argparse.ArgumentParser(
        prog="handoff record-merge",
        description=(
            "Record WHICH task's branch this merge landed on the integration branch (read from the "
            "reflog, the only place the branch NAME survives a fast-forward). The auto-close gate "
            "requires this attribution: 'pinned is on main' alone proves only that SOME task's "
            "merge was audited, not this one's."
        ),
    )
    ap.add_argument("--repo", required=True, help="the repo the merge just happened in")
    args = ap.parse_args(argv)

    try:
        cfg = _config.load()
        verdict = record_merge(cfg, Path(args.repo).expanduser())
    except Exception as e:  # ultimate fail-safe: never obstruct the coordinator's merge
        print(f"⚠️  record-merge: {type(e).__name__}: {e} — 未记归属（窗留人工关）", file=sys.stderr)
        return 0
    if verdict.ok:
        print(f"✅ merge attributed → {verdict.detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
