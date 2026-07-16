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
So NO rule that reads only the graph can tell them apart. That is not an implementation gap; it is
an information-theoretic one, and it is why the obvious candidates all fail:

  * *merge-commit second-parent search* — the second parent IS ``CA`` either way. It also has a
    verified blind spot: real coordinator merges here are usually **fast-forward** (live evidence:
    34 of this repo's 40 ``merge handoff/*`` reflog entries), which leave no merge commit at all,
    and searching the ancestry path for "the merge that brought pinned in" then returns an
    UNRELATED task's merge — attributing A's delivery to someone else's audit.
  * *audit-evidence range* — the coordinator auditing B reviews range ``…..CA`` (B's tip IS ``CA``),
    so the evidence's head equals A's pinned too. Identical, again.
  * *"the task's own branch tip still == pinned"* — true for A as well; it never contradicts.

The only fact that distinguishes them lives OUTSIDE the graph: the branch NAME the coordinator
named at merge time. git records exactly that, in the integration branch's own reflog, for every
merge shape:

    merge handoff/wk-a: Merge made by the 'ort' strategy.
    merge handoff/wk-a: Fast-forward          ← the ff case the graph loses entirely

Why the reflog is read HERE, at close time, and not copied into a ledger
-----------------------------------------------------------------------
An earlier cut of this module captured the name in a ``post-merge`` hook and persisted it to a
per-task ledger. That was the same insight, wired to a mechanism that does not exist where the
work happens: hooks live in ``.git/hooks``, which is per-repo, un-versioned, and installed by this
repo's ``install.sh`` into **this repo only**. Live census at the time of writing:

    attribution ledgers across the whole fleet ... 0
    ``merge handoff/*`` reflog entries already on disk, across 7 projects ... 129

so the ledger attributed nothing anywhere, while the reflog had already recorded every one of
those merges with no deployment at all. Reading the branch's reflog at close time needs no hook,
no install step per project, and no ceremony anybody has to remember for a new project — the
coordinator's ordinary ``git merge`` is the only thing that has to happen, and it already does.

The reflog is also strictly MORE than the name: it is the integration branch's tip over TIME,
which is the only record of a merge having been undone (see the liveness half below).

The attribution invariant
-------------------------
> A window may close only if the integration branch's reflog shows the coordinator merging **this
> task's CANONICAL branch** (``worktree.branch_name``) at a tip EQUAL to this task's pinned
> delivery, AND the integration branch has never since rewound past that delivery.

Under codex [R1]'s chain the coordinator merged ``handoff/B``, so the reflog names only B; A's
window REFUSES (``merge-attribution-unproven``) — a MISSED close, which is the safe direction
(宁可漏关，绝不误关). Stacked branches behave the same way: merging ``handoff/B`` (built atop A)
never names A, so the parent's window waits for a human.

The liveness half (why the NAME alone is not enough)
----------------------------------------------------
An ABANDONED merge must stop vouching, and that is reachable with nobody misbehaving: the
coordinator merges A locally (named in the reflog), hits a problem, ``reset``s it away and never
pushes; later a task stacked on A is reviewed and merged, carrying ``CA`` to main. "A's merge is
named" plus "pinned is on main" would then close A, which no one ever audited as A.

Anchoring liveness on the merge's RESULT cannot catch this, because under a fast-forward the
result IS ``CA`` — asking "is the result still an ancestor of main?" re-asks "is pinned on main?",
the question the gate already answered, so the check is a tautology exactly where 85% of real
merges live. What catches it is the reflog's SEQUENCE: between A's merge and today there is an
entry putting main *below* ``CA`` (the reset), and no graph carries that. So liveness asks:

> since the newest merge that named this task's branch at ``pinned``, has every value the
> integration branch took still contained ``pinned``?

A re-merge after a rewind is handled by taking the NEWEST naming entry: the entries scanned are
only those after it, so a merge that was abandoned and then legitimately redone is live again.

🔴 Honest residual risk (do NOT paper over this)
-----------------------------------------------
NOT a privilege boundary. Workers and the coordinator share one uid, so a worker CAN forge a
reflog line (``.git/logs/refs/heads/main`` is a plain text file it can append to), exactly as it
can forge ``head.json`` today. What changes is the shape of the exposure, and only that: under
codex [R1] a worker needed to do NOTHING — it rode along on a merge the coordinator performed for
someone else. Forging attribution requires writing a deliberate lie. That is a narrower ACCIDENT
surface, not a closed SABOTAGE one. Genuinely closing it needs a separate uid / privilege
boundary — a separate project.

Known gaps, all failing toward MISSED closes (never wrong ones):
  * merges the coordinator makes through ``FETCH_HEAD``/a bare SHA/a remote-tracking ref (the
    canonical branch name is absent from the reflog subject), or in a clone other than
    ``workspace_root/<project>`` (live evidence says it does neither: 129/129 real merges are
    ``git merge <prefix>/<task>`` in that clone);
  * a merge older than the reflog's expiry (``gc.reflogExpire``, 90 days by default), or a repo
    with ``core.logAllRefUpdates`` off — no entry, so nothing is proven;
  * an integration branch rewound below ``pinned`` for any reason OTHER than abandoning this merge
    (a botched recovery, say) — indistinguishable from abandonment, so it is read as abandonment.
Each yields no attribution ⇒ the window stays open for a manual close.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from handoff_fanout import codex_audit as _codex_audit
from handoff_fanout import config as _config
from handoff_fanout import worktree as _worktree

ATTRIBUTION_OK = "ok"

_GIT_SHA_RE = _codex_audit._GIT_SHA_RE  # 7-40 lowercase hex

# ``merge <ref>: <result>`` — the ONE ref form. Group 1 is the merged branch; group 2 is the RESULT
# (``Fast-forward`` vs ``Merge made by …``), which is how a fast-forward is told apart from a merge
# commit — NEVER the parent count, because a fast-forward can land a tip that is ITSELF a merge
# commit (see ``_tip_the_merge_landed``). An octopus merge (``merge a b: …``) does not match and is
# therefore refused rather than half-attributed: ``\S+`` cannot span the space before ``b``.
_MERGE_SUBJECT_RE = re.compile(r"^merge (\S+): (.*)$")


@dataclass
class AttributionVerdict:
    """Close-time verdict: did the COORDINATOR merge THIS task's branch at THIS pinned tip?"""

    ok: bool
    reason: str  # ATTRIBUTION_OK, else a machine refusal token
    detail: str = ""


def _reflog(repo: Path, int_branch: str) -> list[tuple[str, str]] | None:
    """The integration branch's reflog, NEWEST first, as ``(tip_after_this_action, subject)``.

    Reads ``refs/heads/<branch>``'s own reflog, not HEAD's: HEAD's is per-worktree, and the gate
    may be looking at a worker's worktree, whereas branch reflogs live in the repo's common dir and
    so are the same wherever they are read from. None ⇒ unreadable ⇒ the caller refuses.
    """
    rc, out, _err = _worktree._git(
        ["reflog", "show", "--format=%H %gs", f"refs/heads/{int_branch}"], repo
    )
    if rc != 0:
        return None
    entries: list[tuple[str, str]] = []
    for line in out.splitlines():
        sha, _, subject = line.partition(" ")
        if _GIT_SHA_RE.match(sha):
            entries.append((sha, subject))
    return entries


def _tip_the_merge_landed(repo: Path, entry_tip: str, *, is_fast_forward: bool) -> str | None:
    """The branch tip a merge brought in, given the value the integration branch took right after it
    and whether that merge was a fast-forward (the caller reads this from the reflog SUBJECT —
    ``: Fast-forward`` vs ``: Merge made by …`` — NEVER from the parent count; see the trap below):

      * fast-forward → git created no merge commit; the integration branch simply BECAME
        ``entry_tip``, so the landed tip IS ``entry_tip`` — WHATEVER its own parent count;
      * merge commit → git created a new commit whose SECOND parent is the tip that was merged.

    🔴 The trap this dodges — a fast-forward whose landed tip is ITSELF a merge commit: a worker that
    ran ``git merge --no-ff main`` on its own branch to stay in sync (legitimate and common) makes
    its tip a 2-parent merge commit; the coordinator then fast-forwards the integration branch onto
    it. Classifying by parent count would read those 2 parents as "this entry is a merge commit" and
    return the tip's SECOND parent (the ``origin/main`` the worker pulled in) instead of the tip —
    attribution then compares that against pinned, mismatches, and MISSES the close. The subject is
    the only reliable signal, so it, not the graph, decides here.
    None on any git error ⇒ nothing is attributed (fail-safe).
    """
    rc, out, _err = _worktree._git(["rev-list", "--parents", "-n", "1", entry_tip], repo)
    if rc != 0:
        return None
    parts = out.split()  # "<commit> <parent1> [<parent2> …]"
    if not parts:
        return None
    if is_fast_forward:
        return parts[0]  # the branch became entry_tip itself, no matter how many parents it has
    # a merge commit the coordinator created: the merged tip is its second parent. A "Merge made
    # by …" subject on a commit with < 2 parents cannot come from a real merge — refuse rather than
    # guess (fail-safe), the same missed-close-not-wrong-close polarity as everything else here.
    return parts[2] if len(parts) >= 3 else None


def verify_attribution(
    cfg: _config.Config, task: str, pinned: str, *, repo: Path, int_branch: str
) -> AttributionVerdict:
    """Close-time: does ``int_branch``'s reflog prove the coordinator merged THIS task's branch at
    ``pinned``, and that the merge still stands?

    Matches on the CANONICAL branch name — never on whatever branch the worktree happens to sit on,
    which a worker controls. Anything unproven (no reflog, no naming entry, any git error) REFUSES:
    a missed close is always the safe outcome.
    """
    canonical = _worktree.branch_name(cfg, task)
    entries = _reflog(repo, int_branch)
    if entries is None:
        return AttributionVerdict(
            False, "reflog-unreadable", f"cannot read {int_branch}'s reflog in {repo}"
        )
    for i, (tip, subject) in enumerate(entries):
        m = _MERGE_SUBJECT_RE.match(subject)
        if not m or m.group(1) != canonical:
            continue
        is_ff = m.group(2) == "Fast-forward"  # the reflog's own word — see _tip_the_merge_landed
        if _tip_the_merge_landed(repo, tip, is_fast_forward=is_ff) != pinned:
            continue  # a merge of this branch, but at some other tip — says nothing about pinned
        # NEWEST such merge wins, so a merge that was abandoned and later legitimately redone is
        # judged on the redo. Scanning only what came after it is also why an older matching entry
        # need not be tried: its scan range is a superset of this one's, so it cannot fare better.
        return _still_stands(repo, pinned, entries[:i], canonical)
    return AttributionVerdict(
        False,
        "merge-attribution-unproven",
        f"{int_branch}'s reflog records no merge of {canonical} at pinned {pinned[:8]} — the "
        "coordinator merged some OTHER branch that carried this commit (codex [R1] cross-task "
        "mis-close), or merged in a shape/clone that names no branch",
    )


def _still_stands(
    repo: Path, pinned: str, since: list[tuple[str, str]], canonical: str
) -> AttributionVerdict:
    """Has the integration branch held ``pinned`` continuously since that merge? (``since`` = the
    reflog entries NEWER than it.)

    A single value without ``pinned`` in it means the branch was rewound past this delivery — the
    merge was undone, so it vouches for nothing and whatever put ``pinned`` back did so by some
    other route (someone else's audited merge). ``is_ancestor`` collapses "not an ancestor" and
    "git errored" into False, which here means REFUSE either way — the safe polarity, unlike a
    check phrased as "prove X is NOT on the branch".
    """
    for tip in dict.fromkeys(t for t, _subject in since):  # de-duplicated, order irrelevant
        if not _worktree.is_ancestor(repo, pinned, tip):
            return AttributionVerdict(
                False,
                "merge-attribution-abandoned",
                f"{canonical} was merged at pinned {pinned[:8]}, but the integration branch later "
                f"stood at {tip[:8]}, which does not contain it — that merge was undone, so it "
                "vouches for nothing; this commit reached the branch some OTHER way",
            )
    return AttributionVerdict(True, ATTRIBUTION_OK, f"{canonical} merged at {pinned[:8]}")
