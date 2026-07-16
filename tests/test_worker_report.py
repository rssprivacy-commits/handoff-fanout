"""p84 Leg-1 — the RECORD-side gates of auto-close (``handoff worker-report``).

🔴 SAFETY-CRITICAL companion to ``test_autoclose_gate.py``. That file proves the CLOSE-time gate
refuses every unsafe window; this file proves the RECORD-time gates never hand that gate a binding
it would wrongly honor. Supreme rule is the same: 宁可漏关，绝不误关 — every refusal below must
leave NO ``head.json``, which makes the close gate refuse ``pinned-unresolvable`` and the window
simply stay open.

Every scenario runs on a REAL git repo (origin + workspace clone + two worker worktrees). Nothing
about git is mocked — the whole design turns on real ancestry/reachability semantics, so mocking
them would test the mock.

Scenarios (brief §4):
  ① normal delivery → bound → merged → gate closes (the end-to-end point of the whole task)
  ② rebase-only zero delivery      → 闸 A refuses → gate stays ``pinned-unresolvable``  ← core regression
  ③ borrowing another task's SHA   → 闸 B refuses                                       ← core regression
  ④ reverse control: a task recording its OWN commit passes (闸 B never false-fires)
  ④b a written record is NEVER re-litigated by another worker's later branch moves (the p84 trap)
  ⑤ HEAD == spawn base            → refused (vacuous)
  ⑥ git unreachable / not a worktree / missing anchor / any exception → refused (fail-safe)
  ⑦ the bare ``touch`` sentinel keeps its exact old semantics (backward compatible)
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from handoff_fanout import autoclose_gate as gate
from handoff_fanout import config as _config
from handoff_fanout import merge_linkage
from handoff_fanout import worker_report
from handoff_fanout import worktree as _worktree

ISO = "2026-07-15T00:00:00+00:00"
EPOCH = datetime.fromisoformat(ISO).timestamp()
NOW = EPOCH + 7200  # 2h idle — comfortably past the gate's 1800s floor
PROJECT = "demo"
TASK = "wk-b"  # "our" worker
OTHER = "wk-a"  # the other worker, whose un-merged commit wk-b may try to borrow
NONCE = "184f6d9d2b3830af"
BAD_OBJ = "dead" * 10  # a well-formed-looking SHA that resolves to nothing


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _ident(repo: Path) -> None:
    _git(repo, "config", "user.email", "t@t.test")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")


def _commit(wt: Path, text: str, msg: str) -> str:
    """Land one real commit on whatever branch ``wt`` has checked out; return its SHA."""
    (wt / "f.txt").write_text(text)
    _git(wt, "add", "f.txt")
    _git(wt, "commit", "-q", "-m", msg)
    return _git(wt, "rev-parse", "HEAD")


def _merge_to_origin_main(world: dict, branch: str, *, ff: bool = False) -> None:
    """What the coordinator does after a GREEN audit: merge the worker's branch on ITS OWN clone,
    then publish. Modelled on this repo's real history (``git reflog`` on the live main repo: 40/40
    worker merges are ``git merge handoff/<task>`` on the workspace clone; 0 via ``FETCH_HEAD``).

    Merging on the clone — not inside ``origin`` — is what puts the merged branch's NAME into the
    integration branch's reflog, which is the ONLY record of which task was merged. Nothing else is
    done here on purpose: attribution needs no hook, no CLI and no ledger, so a fixture that had to
    call one would not be modelling the coordinator. ``ff=True`` models the fast-forward shape —
    live evidence that it is the common one: 34 of this repo's 40 real worker merges.

    Pushing is THE non-forgeable half of the design invariant — a worker cannot do it (red-line #3:
    a push to main needs a GREEN pre-push audit-check), which is why "on origin/main" stands in for
    "audited" at close time. Attribution then answers the question that being-on-main cannot: WHOSE
    audit it was.
    """
    repo = world["main_repo"]
    _git(repo, "merge", "--ff-only" if ff else "--no-ff", *([] if ff else ["-m", f"merge {branch}"]), branch)
    _git(repo, "push", "--quiet", "origin", "main")


def _forge_attribution(world: dict, task: str, tip: str) -> None:
    """Hand-write a reflog line no merge of this task produced.

    🔴 This is not a trick to make a test pass — it is the honest residual, executable: workers and
    the coordinator share one uid, so a worker CAN append to ``.git/logs/refs/heads/main``, exactly
    as it can forge ``head.json`` today. Used in ``test_a_forged_attribution_line_is_not_a_
    privilege_boundary`` to state the limit out loud rather than imply a guarantee that is absent.

    The forged line copies the shape git itself writes: ``<old> <new> <who> <when>\\t<subject>``.
    """
    log = world["main_repo"] / ".git" / "logs" / "refs" / "heads" / "main"
    old = _git(world["main_repo"], "rev-parse", "main")
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"{old} {tip} t <t@t.test> 1700000000 +0000\tmerge handoff/{task}: Fast-forward\n")


def _write_transcript(projects_root: Path, wt: Path, ts: str = ISO) -> None:
    """A settled, long-idle transcript (``assistant_turn``) so the gate's idle predicate passes."""
    tdir = projects_root / gate._reclaim.transcript_project_dir_name(wt)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "t.jsonl").write_text(
        json.dumps(
            {"type": "assistant", "timestamp": ts, "message": {"content": [{"type": "text", "text": "done"}]}}
        )
        + "\n"
    )


def _close_gate(world: dict, task: str):
    return gate.gate_task_git_terminal(
        world["cfg"], PROJECT, task, now_epoch=NOW, projects_root=world["projects_root"]
    )


def _verify_attr(world: dict, task: str, pinned: str):
    """``verify_attribution`` as the gate calls it: against the real repo + the real reflog."""
    return merge_linkage.verify_attribution(
        world["cfg"], task, pinned, repo=world["main_repo"], int_branch="main"
    )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """origin (main = C0) + a workspace clone + TWO worker worktrees (``wk-a``, ``wk-b``), each on
    its own ``handoff/<task>`` branch at the shared base C0, with the spawn-time anchors written
    BEFORE either worker ran. Nothing is committed or merged yet: this is the clean record-time
    world each test drives its own scenario from.
    """
    home = tmp_path / "handoff"
    home.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    projects_root = tmp_path / "transcripts"
    projects_root.mkdir()

    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "--quiet", "--initial-branch=main")
    _ident(origin)
    # The coordinator now merges on its own clone and PUSHES (the real flow), so origin must accept
    # a push to its checked-out branch. Its refs are what everything reads; its worktree is unused.
    _git(origin, "config", "receive.denyCurrentBranch", "ignore")
    (origin / "f.txt").write_text("base\n")
    _git(origin, "add", "f.txt")
    _git(origin, "commit", "-q", "-m", "C0 base")
    c0 = _git(origin, "rev-parse", "HEAD")

    main_repo = ws_root / PROJECT
    _git(tmp_path, "clone", "--quiet", str(origin), str(main_repo))
    _ident(main_repo)

    # A real config.json pins workspace_root INSIDE tmp, so `_config.load()` (which the CLI calls
    # for itself) can never resolve the machine's real ~/Projects/<project>.
    (home / "config.json").write_text(json.dumps({"workspace_root": str(ws_root)}))
    cfg = _config.load()

    # 🔴 red-line #2 (history: a worker test wrote into the LIVE HANDOFF_HOME → the real watchdog
    # spawned orphan windows and burned quota). Assert isolation before anything is written.
    assert str(cfg.home).startswith(str(tmp_path)), cfg.home
    assert str(cfg.queue_dir(PROJECT)).startswith(str(tmp_path))
    assert str(cfg.ack_dir(PROJECT)).startswith(str(tmp_path))

    ack = cfg.ack_dir(PROJECT)
    ack.mkdir(parents=True, exist_ok=True)
    queue = cfg.queue_dir(PROJECT)
    queue.mkdir(parents=True, exist_ok=True)

    wts: dict[str, Path] = {}
    for task in (OTHER, TASK):
        wt = _worktree.worktree_path(cfg, PROJECT, task)
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(main_repo, "worktree", "add", "--quiet", "-b", f"handoff/{task}", str(wt), c0)
        wts[task] = wt
        # spawn-time anchors: written before the worker ran, independent of anything it can write.
        (ack / f"{task}.worktree").write_text(
            json.dumps({"base_sha": c0, "branch": f"handoff/{task}", "integration_branch": "main"})
        )
        (queue / f"{task}.singlepane").write_text(
            json.dumps({"role": "worker", "isolation": "worktree", "spawn_nonce": NONCE})
        )
        _write_transcript(projects_root, wt)

    return {
        "cfg": cfg, "home": home, "projects_root": projects_root, "origin": origin,
        "main_repo": main_repo, "c0": c0, "ack": ack, "queue": queue,
        "wt": wts[TASK], "wt_other": wts[OTHER],
    }


# ─── ① the point of the whole task: zero-ceremony auto-close, end to end ─────


def test_normal_delivery_binds_and_the_window_auto_closes_after_the_merge(world):
    """The headline behavior: worker delivers → ``worker-report`` binds it → coordinator merges +
    pushes → the window auto-closes. NO ``handoff worktree record-head`` anywhere in this flow —
    that manual step is exactly what p84 removed (``hf-model-actuator`` hung 9 days on it).
    """
    c1 = _commit(world["wt"], "worker work\n", "C1 wk-b delivery")

    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0

    assert (world["ack"] / f"{TASK}.worker_reported").is_file()
    rec = json.loads((world["ack"] / f"{TASK}.head.json").read_text())
    assert rec["head_sha"] == c1
    assert rec["recorded_by"] == "worker-report"
    assert rec["base_sha"] == world["c0"]
    assert rec["integration_sha"] == world["c0"]  # the record-time snapshot of origin/main

    # Before the merge the gate REFUSES: a binding alone never closes anything — the delivery must
    # actually reach origin/main (= it passed the pre-push dual-brain gate = it was audited).
    d0 = _close_gate(world, TASK)
    assert d0.close_ok is False
    assert d0.reason == "not-merged", f"{d0.reason}: {d0.detail}"

    _merge_to_origin_main(world, f"handoff/{TASK}")

    d1 = _close_gate(world, TASK)
    assert d1.close_ok is True, f"expected close_ok, got {d1.reason}: {d1.detail}"
    assert d1.evidence["pinned_sha"] == c1
    assert d1.nonce == NONCE


def test_cli_subcommand_is_wired(world):
    """``handoff worker-report`` must dispatch (the brief teaches this exact command line)."""
    from handoff_fanout import cli

    _commit(world["wt"], "worker work\n", "C1")
    assert cli.main(["worker-report", "--task", TASK, "--project", PROJECT]) == 0
    assert (world["ack"] / f"{TASK}.head.json").is_file()


# ─── ② core regression: the rebase-only zero-delivery hole (design §3.0) ─────


def test_rebase_only_sync_is_refused_so_a_zero_delivery_window_never_closes(world):
    """🔴 THE reason 闸 A exists. A worker that did nothing but ``git rebase origin/main`` (an
    everyday, non-malicious sync) defeats EVERY close-time predicate — design v1 (derive pinned
    from the live worktree HEAD) would have closed this zero-delivery window. codex [R2] refused
    v1; p84 reproduced it by hand; this test is that reproduction, frozen.
    """
    # someone else's work lands on origin/main
    (world["origin"] / "f.txt").write_text("someone else\n")
    _git(world["origin"], "add", "f.txt")
    _git(world["origin"], "commit", "-q", "-m", "C2 another task, merged")
    c2 = _git(world["origin"], "rev-parse", "HEAD")

    # the worker syncs. That is ALL it does — it delivered nothing.
    _git(world["wt"], "fetch", "--quiet", "origin")
    _git(world["wt"], "rebase", "--quiet", "origin/main")
    assert _git(world["wt"], "rev-parse", "HEAD") == c2

    # Prove the danger is real: all four surviving close-time predicates PASS on this HEAD, which
    # is why the record-time gate is the only thing standing between it and a wrong close.
    assert c2 != world["c0"]  # vacuous-no-advance: passes
    assert _worktree.is_ancestor(world["wt"], world["c0"], c2)  # base→HEAD advance: passes
    assert _worktree.is_ancestor(world["wt"], c2, c2)  # HEAD already on main: reads as "merged"
    assert not _worktree.is_dirty(world["wt"])  # dirty: passes

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "already-on-integration", f"{v.reason}: {v.detail}"

    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    assert (world["ack"] / f"{TASK}.worker_reported").is_file()  # delivery still reported...
    assert not (world["ack"] / f"{TASK}.head.json").exists()  # ...but NOTHING bound

    d = _close_gate(world, TASK)
    assert d.close_ok is False
    assert d.reason == "pinned-unresolvable", f"{d.reason}: {d.detail}"


# ─── ③ core regression: borrowing another task's un-merged commit (codex v2 [R2]) ──


def test_borrowing_another_tasks_unmerged_commit_is_refused(world):
    """🔴 THE reason 闸 B exists. 闸 A only proves "this SHA is not on main YET" — not "this SHA is
    THIS task's". Worker B points its branch at task A's un-merged ``CA``; when the coordinator
    audits and merges **A**, B's window (zero delivery, never audited) would close.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    _git(world["wt"], "reset", "--hard", ca)  # B claims A's commit as its own branch tip

    # 闸 A alone would let this straight through — CA genuinely is not on origin/main yet.
    assert isinstance(
        worker_report._gate_a_not_on_integration(world["cfg"], world["wt"], ca),
        worker_report._IntSnapshot,
    )

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "cross-task-reachable", f"{v.reason}: {v.detail}"
    assert f"handoff/{OTHER}" in v.detail

    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    assert not (world["ack"] / f"{TASK}.head.json").exists()

    # The counterfactual that keeps 闸 B honest: force-write the binding 闸 B refused (i.e. pretend
    # 闸 B is gone) and let the coordinator merge task A. Pre-fix1 this asserted `close_ok is True` —
    # the wrong close 闸 B alone was preventing. It is now caught a SECOND time at close time, by
    # attribution: the coordinator merged `handoff/wk-a`, so ONLY wk-a is attributed and wk-b's
    # window refuses. The two gates are DEFENCE IN DEPTH, not redundancy — 闸 B refuses earlier
    # (nothing is ever recorded) and with a record-time reason, and it is the only one of the two
    # that also covers a coordinator merge which never reaches this ledger at all (hook absent /
    # another clone / a window merged before the ledger existed — see `attribute=False`).
    (world["ack"] / f"{TASK}.head.json").write_text(json.dumps({"task": TASK, "head_sha": ca}))
    _merge_to_origin_main(world, f"handoff/{OTHER}")
    d = _close_gate(world, TASK)
    assert d.close_ok is False
    assert d.reason == "merge-attribution-unproven", f"{d.reason}: {d.detail}"

    # …and with attribution ALSO unavailable (the pre-fix1 world), the harm 闸 B prevents is real:
    # nothing else in the gate objects to closing wk-b on wk-a's audited merge.
    _forge_attribution(world, TASK, ca)
    assert _close_gate(world, TASK).close_ok is True  # ← the harm 闸 B prevents, still real


def test_detached_head_on_another_tasks_commit_is_also_refused(world):
    """Same theft, gentler shape: B leaves its own branch alone and just checks out A's commit."""
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    _commit(world["wt"], "b work\n", "C1 wk-b own work")
    _git(world["wt"], "checkout", "--quiet", "--detach", ca)

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "cross-task-reachable", f"{v.reason}: {v.detail}"


# ─── ③b core regression: codex [R1] — merging ANOTHER task must not close this one ──


def test_a_merge_of_another_task_never_closes_this_task(world):
    """🔴🔴 THE codex [R1] repro, frozen. Task A records its delivery entirely legitimately; only
    AFTERWARDS does B point its own branch at ``CA``. The coordinator reviews **B's** task context
    and merges ``handoff/B`` — it never reads A's report. Pre-fix1, A's window closed anyway:
    pinned ``CA`` was on origin/main and every other predicate held. A was never audited AS A.

    Note what makes this un-decidable from the graph: at this moment ``handoff/wk-a`` and
    ``handoff/wk-b`` point at the SAME commit, so merging either produces an identical history.
    Only the branch NAME the coordinator uttered distinguishes them, and only attribution keeps it.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0  # A records, cleanly
    assert (world["ack"] / f"{OTHER}.head.json").is_file()

    _git(world["wt"], "reset", "--hard", ca)  # B claims A's tip — AFTER A's record was written
    assert _git(world["wt"], "rev-parse", "HEAD") == _git(world["wt_other"], "rev-parse", "HEAD")

    _merge_to_origin_main(world, f"handoff/{TASK}")  # 🔴 the coordinator audits + merges **B**

    # Everything the pre-fix1 gate looked at still says "close A": the delivery is on main,
    # the live head matches, the tree is clean. Only attribution objects.
    assert _worktree.is_ancestor(world["main_repo"], ca, "origin/main")
    d = _close_gate(world, OTHER)
    assert d.close_ok is False, "A must NOT close on a merge the coordinator did for B"
    assert d.reason == "merge-attribution-unproven", f"{d.reason}: {d.detail}"

    # …and B, whose branch WAS merged, is attributed — but still cannot close, because 闸 B never
    # let it record a binding. Both halves hold at once.
    assert _close_gate(world, TASK).reason == "pinned-unresolvable"


def test_a_stacked_childs_merge_never_closes_the_parent(world):
    """The same defect with NO misbehaviour anywhere — the shape that makes it an accident surface
    rather than an attack: B is simply *stacked* on A (an everyday way to build on unmerged work).
    Merging B carries A's ``CA`` onto main, and pre-fix1 that closed A's window even though the
    coordinator only ever reviewed B. No ``reset``, no borrowed SHA, no bad intent.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0  # A records, cleanly

    _git(world["wt"], "reset", "--hard", ca)  # B starts from A's work…
    _commit(world["wt"], "b on top of a\n", "CB wk-b, stacked on CA")  # …and adds its own

    _merge_to_origin_main(world, f"handoff/{TASK}")  # coordinator reviews + merges **B** only

    assert _worktree.is_ancestor(world["main_repo"], ca, "origin/main")  # A's work IS on main…
    d = _close_gate(world, OTHER)
    assert d.close_ok is False, "the parent must not close on its child's merge"
    assert d.reason == "merge-attribution-unproven", f"{d.reason}: {d.detail}"


def test_a_merge_the_reflog_cannot_name_never_closes_anything(world):
    """The coordinator merged in a shape that names no branch (``FETCH_HEAD``/a bare SHA), or from
    a clone other than ``workspace_root/<project>``, or so long ago the reflog has expired. Nothing
    can be reconstructed after the fact (that is the whole point — the graph cannot answer it), so
    every such window REFUSES and waits for a human. This is the honest residual of the fix.

    Live evidence that it is a residual and not the common case: 129/129 real coordinator merges
    across 7 projects are ``git merge <prefix>/<task>`` in that clone.
    """
    c1 = _commit(world["wt"], "worker work\n", "C1 wk-b delivery")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    _git(world["main_repo"], "fetch", "--quiet", ".", f"handoff/{TASK}")
    _git(world["main_repo"], "merge", "--no-ff", "FETCH_HEAD", "-m", "merged via FETCH_HEAD")
    _git(world["main_repo"], "push", "--quiet", "origin", "main")

    assert _worktree.is_ancestor(world["main_repo"], c1, "origin/main")
    d = _close_gate(world, TASK)
    assert d.close_ok is False
    assert d.reason == "merge-attribution-unproven", f"{d.reason}: {d.detail}"


def test_a_forged_attribution_line_is_not_a_privilege_boundary(world):
    """🔴 The honest residual, executable. Worker and coordinator share a uid, so a worker CAN
    append a line to ``.git/logs/refs/heads/main`` that no merge produced — exactly as it can forge
    ``head.json`` today. This test exists so the limit is STATED, not implied away: what attribution
    removes is the FREE ride (codex [R1] needed no forgery at all — the worker did nothing and the
    coordinator's merge of someone else closed its window). Deliberate sabotage still needs a real
    privilege boundary (separate uid), which is a separate project.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0
    _git(world["wt"], "reset", "--hard", ca)
    _merge_to_origin_main(world, f"handoff/{TASK}")

    assert _close_gate(world, OTHER).reason == "merge-attribution-unproven"  # refused…
    _forge_attribution(world, OTHER, ca)  # …until the worker simply writes the lie
    assert _close_gate(world, OTHER).close_ok is True


# ─── ④ reverse control: 闸 B must never fire on the normal path ──────────────


def test_task_recording_its_own_commit_passes(world):
    """④ 反向对照 — without this, a 闸 B that refused everything would "pass" every other test."""
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, OTHER)
    assert v.ok is True, f"{v.reason}: {v.detail}"
    assert v.head_sha == ca
    assert v.reason == worker_report.BIND_OK


def test_a_written_record_is_never_relitigated_by_a_later_branch_move(world):
    """🔴 the p84 trap (design §3.1): 闸 B is a RECORD-TIME snapshot, NEVER re-checked at close
    time. Branch refs are mutable — re-checking would let worker B (by resetting its own branch
    onto ``CA``) RETROACTIVELY invalidate task A's legitimate record, and A's window could then
    never close again. This test fails the moment anyone adds a close-time re-check.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0  # A records, cleanly

    _git(world["wt"], "reset", "--hard", ca)  # B pollutes AFTERWARDS
    _merge_to_origin_main(world, f"handoff/{OTHER}")  # A's delivery is audited + merged

    d = _close_gate(world, OTHER)
    assert d.close_ok is True, f"A's record must survive B's meddling; got {d.reason}: {d.detail}"


# ─── ⑤ vacuous: the worker never advanced ────────────────────────────────────


def test_untouched_worktree_is_refused_vacuous(world):
    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "vacuous-no-advance", f"{v.reason}: {v.detail}"


# ─── ⑥ fail-safe family: any uncertainty records NOTHING ─────────────────────


def test_missing_worktree_is_refused_but_the_sentinel_still_lands(world):
    """A non-worktree (or removed-worktree) session has no delivery commit to bind — but its
    delivery REPORT is a §6b obligation and must never depend on git."""
    shutil.rmtree(world["wt"])

    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    assert (world["ack"] / f"{TASK}.worker_reported").is_file()
    assert not (world["ack"] / f"{TASK}.head.json").exists()

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.reason == "worktree-not-git"


def test_unreachable_remote_is_refused(world):
    """git unreachable ⇒ we cannot prove the HEAD is not ALREADY on main ⇒ record nothing.
    A stale local view is the DANGEROUS direction, so 闸 A never falls back to it."""
    _commit(world["wt"], "worker work\n", "C1")
    _git(world["main_repo"], "remote", "set-url", "origin", str(world["home"] / "gone"))

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "ref-fetch-failed", f"{v.reason}: {v.detail}"


def test_missing_base_anchor_is_refused(world):
    _commit(world["wt"], "worker work\n", "C1")
    (world["ack"] / f"{TASK}.worktree").unlink()

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "base-anchor-missing", f"{v.reason}: {v.detail}"


def test_corrupt_base_anchor_is_refused(world):
    _commit(world["wt"], "worker work\n", "C1")
    (world["ack"] / f"{TASK}.worktree").write_text("{not json")

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "base-anchor-missing", f"{v.reason}: {v.detail}"


def test_an_unexpected_exception_records_nothing_and_still_reports(world, monkeypatch):
    """The ultimate fail-safe: ANY exception ⇒ no binding, but the delivery report survives."""
    _commit(world["wt"], "worker work\n", "C1")

    def boom(*_a, **_k):
        raise RuntimeError("git went to lunch")

    monkeypatch.setattr(worker_report, "evaluate_binding", boom)
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    assert (world["ack"] / f"{TASK}.worker_reported").is_file()
    assert not (world["ack"] / f"{TASK}.head.json").exists()


def test_ancestry_probe_error_is_not_read_as_not_on_main(world):
    """🔴 the fail-OPEN trap this module dodges: ``merge-base --is-ancestor`` exits 128 on a bad
    object, and ``worktree.is_ancestor`` collapses that into the SAME ``False`` a genuine "not an
    ancestor" gives. Using it in 闸 A would make an unreadable repo read as "not on main" =
    silently PASS. Hence ``_ancestor_rc``'s three-way triage.
    """
    head = _commit(world["wt"], "worker work\n", "C1")

    assert worker_report._ancestor_rc(world["wt"], BAD_OBJ, head) not in (0, 1)  # an ERROR...
    assert _worktree.is_ancestor(world["wt"], BAD_OBJ, head) is False  # ...that is_ancestor hides
    assert worker_report._ancestor_rc(world["wt"], world["c0"], head) == 0  # real ancestor
    assert worker_report._ancestor_rc(world["wt"], head, world["c0"]) == 1  #真 not-ancestor


def test_slug_validation_rejects_before_writing_anything(world):
    assert worker_report.main(["--task", "../evil", "--project", PROJECT]) == 2
    assert not list(world["ack"].glob("*.worker_reported"))


# ─── ⑦ backward compatibility with the bare `touch` the old briefs taught ────


def test_bare_touch_sentinel_keeps_its_exact_old_semantics(world):
    """The bare ``touch`` is NOT removed: it still reports delivery and still binds nothing, so a
    worker (or an old brief) that uses it behaves exactly as it did before p84 — reported, and
    left for a manual close.
    """
    _commit(world["wt"], "worker work\n", "C1")
    (world["ack"] / f"{TASK}.worker_reported").touch()

    assert (world["ack"] / f"{TASK}.worker_reported").is_file()
    assert not (world["ack"] / f"{TASK}.head.json").exists()
    d = _close_gate(world, TASK)
    assert d.close_ok is False
    assert d.reason == "pinned-unresolvable"


def test_cli_sentinel_is_indistinguishable_from_a_bare_touch(world):
    """Every existing consumer only asks ``.is_file()`` on this path — the CLI must produce the
    same empty file at the same path, so none of them can tell the two channels apart."""
    _commit(world["wt"], "worker work\n", "C1")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0

    sentinel = world["ack"] / f"{TASK}.worker_reported"
    assert sentinel.is_file()
    assert sentinel.read_bytes() == b""


def test_record_head_and_worker_report_write_the_same_pinned_channel(world):
    """``worker-report`` supersedes the manual ``record-head`` for workers without forking the
    format: both feed ``reclaim._pinned_sha`` through the same ``head.json`` ``head_sha`` key."""
    from handoff_fanout import reclaim

    c1 = _commit(world["wt"], "worker work\n", "C1")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0

    pinned, src = reclaim._pinned_sha(world["cfg"], PROJECT, TASK)
    assert (pinned, src) == (c1, "head.json")


# ─── ⑧ merge attribution: reading WHICH branch the coordinator merged, from the reflog ──


def test_a_fast_forward_merge_is_attributed_and_the_window_closes(world):
    """🔴 The shape that killed the merge-commit approach, and the shape 85% of this repo's real
    merges take (34/40 live ``merge handoff/*`` reflog entries). A ff merge leaves NO merge commit,
    so there is no second parent to inspect — the reflog names the branch even then.
    """
    c1 = _commit(world["wt"], "worker work\n", "C1 wk-b delivery")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0

    _merge_to_origin_main(world, f"handoff/{TASK}", ff=True)
    assert _git(world["main_repo"], "rev-parse", "HEAD") == c1  # ff: main IS the delivery commit

    v = _verify_attr(world, TASK, c1)
    assert v.ok is True, f"{v.reason}: {v.detail}"
    assert _close_gate(world, TASK).close_ok is True


def test_a_no_ff_merge_is_attributed_and_the_window_closes(world):
    """The other real shape (6/40): a merge commit, whose SECOND parent is the tip that was merged.
    ④ 反向对照 for the ff test — both shapes must close, or the fix has traded mis-closes for
    blanket missed ones.
    """
    c1 = _commit(world["wt"], "worker work\n", "C1 wk-b delivery")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0

    _merge_to_origin_main(world, f"handoff/{TASK}")  # --no-ff
    head = _git(world["main_repo"], "rev-parse", "HEAD")
    assert head != c1 and _git(world["main_repo"], "rev-parse", "HEAD^2") == c1  # a real merge commit

    v = _verify_attr(world, TASK, c1)
    assert v.ok is True, f"{v.reason}: {v.detail}"
    assert _close_gate(world, TASK).close_ok is True


def test_a_fast_forward_whose_landed_tip_is_itself_a_merge_commit_closes(world):
    """🔴 REGRESSION (p84 fix3). A worker keeps its branch in sync with ``git merge --no-ff main``
    (a legitimate, common move), which makes its OWN tip a 2-parent merge commit; the coordinator
    then FAST-FORWARDS main onto it. Classifying ff-vs-merge-commit by the tip's PARENT COUNT would
    see 2 parents, read the ff as a merge commit, and return the tip's SECOND parent (the
    ``origin/main`` the worker pulled in) instead of the tip itself — attribution then mismatches
    pinned and the window MISSES the close (safe direction, but a real usable-close lost). The
    reflog SUBJECT (``: Fast-forward``) is the only reliable ff signal, so it is what must decide.
    """
    # main advances on a DISJOINT file so the worker's sync-merge is a real (2-parent) merge
    # commit with no conflict, not a no-op fast-forward.
    (world["main_repo"] / "adv.txt").write_text("unrelated main advance\n")
    _git(world["main_repo"], "add", "adv.txt")
    _git(world["main_repo"], "commit", "-q", "-m", "Cx: unrelated advance on main")
    adv = _git(world["main_repo"], "rev-parse", "HEAD")
    _git(world["main_repo"], "push", "--quiet", "origin", "main")

    _commit(world["wt"], "worker work\n", "C1 wk-b delivery")
    _git(world["wt"], "merge", "--no-ff", "-m", "sync main into handoff/wk-b", "main")
    ca = _git(world["wt"], "rev-parse", "HEAD")
    assert _git(world["wt"], "rev-parse", "HEAD^2") == adv  # the tip really IS a 2-parent merge commit
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0  # pins ca (the merge commit)

    _merge_to_origin_main(world, f"handoff/{TASK}", ff=True)  # coordinator FAST-FORWARDS onto ca
    assert _git(world["main_repo"], "rev-parse", "HEAD") == ca  # ff: main IS the merge-commit tip
    subject = _git(world["main_repo"], "reflog", "show", "--format=%gs", "refs/heads/main").splitlines()[0]
    assert subject == f"merge handoff/{TASK}: Fast-forward", subject  # the subject the fix classifies on

    v = _verify_attr(world, TASK, ca)
    assert v.ok is True, f"{v.reason}: {v.detail}"
    assert _close_gate(world, TASK).close_ok is True


def test_a_worker_merging_inside_its_own_worktree_attributes_nothing(world):
    """🔴 A worker CAN run ``git merge`` in its own worktree, and worktrees share the repo. It must
    never be able to mint its own attribution that way.

    Reading the INTEGRATION BRANCH's reflog (``refs/heads/main``) rather than HEAD's makes this
    structural rather than guarded: a merge on ``handoff/wk-b`` writes ``handoff/wk-b``'s reflog and
    leaves main's untouched (verified below by counting), so there is nothing for a check to miss.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0
    before = _git(world["main_repo"], "reflog", "show", "--format=%H", "refs/heads/main")

    _git(world["wt"], "merge", "--no-ff", f"handoff/{OTHER}", "-m", "worker merges A into its own branch")

    assert _git(world["main_repo"], "reflog", "show", "--format=%H", "refs/heads/main") == before
    v = _verify_attr(world, OTHER, ca)
    assert v.ok is False
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_merging_a_non_task_branch_attributes_nothing(world):
    """``merge origin/main`` and friends are not worker deliveries — the reflog names them, but
    never as this task's canonical branch, so they attribute nothing to anybody."""
    c1 = _commit(world["wt"], "worker work\n", "C1")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    _git(world["main_repo"], "branch", "release", f"handoff/{TASK}")  # same tip, different NAME
    _git(world["main_repo"], "merge", "--no-ff", "release", "-m", "ship")
    _git(world["main_repo"], "push", "--quiet", "origin", "main")

    assert _worktree.is_ancestor(world["main_repo"], c1, "origin/main")  # the commit IS on main…
    v = _verify_attr(world, TASK, c1)
    assert v.ok is False, "a merge of some other branch that happens to carry this commit"
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_an_unattributable_merge_shape_attributes_nothing(world):
    """``git merge FETCH_HEAD`` loses the branch name — the reflog keeps only a bare SHA
    (verified: ``merge fc1a881bb3d2…: Merge made by the 'ort' strategy.``), which names no task.
    Refuse (⇒ missed close) rather than guess from the graph, which provably cannot answer it.
    This is a REAL residual of the fix, not a hypothetical.
    """
    c1 = _commit(world["wt"], "worker work\n", "C1")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    _git(world["main_repo"], "fetch", "--quiet", ".", f"handoff/{TASK}")
    _git(world["main_repo"], "merge", "--no-ff", "FETCH_HEAD", "-m", "merged via FETCH_HEAD")
    _git(world["main_repo"], "push", "--quiet", "origin", "main")

    v = _verify_attr(world, TASK, c1)
    assert v.ok is False
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_an_octopus_merge_attributes_nothing(world):
    """Two branches in one merge: ``merge a b: …``. Half-attributing would be worse than refusing,
    so the subject pattern accepts exactly ONE ref and this falls through to a refusal."""
    for wt, name in ((world["wt"], "b"), (world["wt_other"], "a")):
        (wt / f"{name}.txt").write_text(f"{name} work\n")  # disjoint files: a real octopus, no conflict
        _git(wt, "add", f"{name}.txt")
        _git(wt, "commit", "-q", "-m", f"C-{name}")
    cb = _git(world["wt"], "rev-parse", "HEAD")
    _git(world["main_repo"], "merge", "-m", "octopus", f"handoff/{TASK}", f"handoff/{OTHER}")

    v = _verify_attr(world, TASK, cb)
    assert v.ok is False
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_an_abandoned_merge_vouches_for_nothing(world):
    """🔴 Reachable with NOBODY misbehaving. The coordinator merges A locally (the reflog names it),
    finds a problem, ``reset``s it away and never pushes. Later a task stacked on A is reviewed and
    merged, carrying ``CA`` to main. "A's merge is named" + "pinned is on main" would close A on an
    audit that was explicitly abandoned — the reflog's SEQUENCE is what says otherwise.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0
    _git(world["main_repo"], "merge", "--no-ff", f"handoff/{OTHER}", "-m", "merge A")  # named…
    _git(world["main_repo"], "reset", "--hard", world["c0"])  # …then abandoned, never pushed

    # B is stacked on A and IS reviewed + merged, which carries CA onto main.
    _git(world["wt"], "reset", "--hard", ca)
    _commit(world["wt"], "b on top\n", "CB stacked on CA")
    _merge_to_origin_main(world, f"handoff/{TASK}")

    assert _worktree.is_ancestor(world["main_repo"], ca, "origin/main")  # pinned IS on main…
    d = _close_gate(world, OTHER)
    assert d.close_ok is False, "an abandoned merge must not vouch for a close"
    assert d.reason == "merge-attribution-abandoned", f"{d.reason}: {d.detail}"


def test_an_abandoned_fast_forward_merge_vouches_for_nothing(world):
    """🔴 RED-A regression. The SAME abandonment as above, in the shape 85% of this repo's real
    merges actually take. A ff merge creates no merge commit, so a liveness check anchored on the
    merge's RESULT asks only "is pinned on main?" — the question the gate already answered — and the
    abandoned merge keeps vouching. Nobody misbehaves. Only the reflog's sequence records the reset.
    """
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0
    _git(world["main_repo"], "merge", "--ff-only", f"handoff/{OTHER}")
    assert _git(world["main_repo"], "rev-parse", "HEAD") == ca  # ff: main IS CA, no merge commit
    _git(world["main_repo"], "reset", "--hard", world["c0"])  # abandoned, never pushed

    # B is stacked on A and IS reviewed + merged (ff again), which carries CA onto main.
    _git(world["wt"], "reset", "--hard", ca)
    _commit(world["wt"], "b on top\n", "CB stacked on CA")
    _merge_to_origin_main(world, f"handoff/{TASK}", ff=True)

    assert _worktree.is_ancestor(world["main_repo"], ca, "origin/main")  # pinned IS on main…
    d = _close_gate(world, OTHER)
    assert d.close_ok is False, "an abandoned ff merge must not vouch for a close"
    assert d.reason == "merge-attribution-abandoned", f"{d.reason}: {d.detail}"


def test_a_merge_redone_after_being_abandoned_is_live_again(world):
    """④ 反向对照 for liveness: the coordinator abandons A's merge, re-audits, and merges it again.
    Judging on the NEWEST naming entry means the rewind sits BEFORE it and is not scanned — so a
    redone merge closes normally. Without this, "abandoned" would be a one-way trapdoor.
    """
    _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0
    _git(world["main_repo"], "merge", "--ff-only", f"handoff/{OTHER}")
    _git(world["main_repo"], "reset", "--hard", world["c0"])  # abandoned…
    _merge_to_origin_main(world, f"handoff/{OTHER}", ff=True)  # …re-audited and merged again

    d = _close_gate(world, OTHER)
    assert d.close_ok is True, f"{d.reason}: {d.detail}"


def test_attribution_matches_the_canonical_branch_never_a_live_one(world):
    """Matching is on ``worktree.branch_name`` — the canonical name — so a merge of some OTHER
    branch sitting at the same tip can never satisfy it. This is codex [R1] itself: B points its
    branch at A's commit and the coordinator merges B."""
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    assert worker_report.main(["--task", OTHER, "--project", PROJECT]) == 0
    _git(world["wt"], "reset", "--hard", ca)  # B borrows A's un-merged commit
    _merge_to_origin_main(world, f"handoff/{TASK}")  # the coordinator reviews and merges B only

    v = _verify_attr(world, OTHER, ca)
    assert v.ok is False
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_attribution_at_a_different_tip_does_not_carry(world):
    """Attribution binds a branch AND a tip: an earlier merge of this task's branch says nothing
    about a later, unreviewed commit on it."""
    c1 = _commit(world["wt"], "first\n", "C1")
    _merge_to_origin_main(world, f"handoff/{TASK}")
    c2 = _commit(world["wt"], "second, never reviewed\n", "C2")

    assert _verify_attr(world, TASK, c1).ok is True  # the reviewed tip stands…
    v = _verify_attr(world, TASK, c2)  # …the later one borrows nothing from it
    assert v.ok is False
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_a_garbled_reflog_never_fails_open(world):
    """Garbage in the reflog proves nothing; it must not crash the gate, and it must not pass.
    (Lines that do not start with a SHA are skipped, so a truncated/garbled log degrades to "no
    entry" = refuse, never to an exception or a pass.)"""
    c1 = _commit(world["wt"], "worker work\n", "C1")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    _merge_to_origin_main(world, f"handoff/{TASK}", ff=True)
    assert _verify_attr(world, TASK, c1).ok is True  # …proven, until the log is mangled

    log = world["main_repo"] / ".git" / "logs" / "refs" / "heads" / "main"
    log.write_text("{not a reflog at all\n\nzzzz not a sha\n")
    v = _verify_attr(world, TASK, c1)
    assert v.ok is False
    assert v.reason == "merge-attribution-unproven", f"{v.reason}: {v.detail}"


def test_a_missing_integration_branch_is_refused_not_crashed(world):
    """``reflog show`` on a branch that does not resolve exits non-zero — refuse, never raise.
    (An EMPTY reflog is a different, benign case: rc=0 + no entries ⇒ nothing proven ⇒ refuse.)"""
    c1 = _commit(world["wt"], "worker work\n", "C1")
    v = merge_linkage.verify_attribution(
        world["cfg"], TASK, c1, repo=world["main_repo"], int_branch="no-such-branch"
    )
    assert v.ok is False
    assert v.reason == "reflog-unreadable", f"{v.reason}: {v.detail}"


# ─── ⑨ 🔴 RED-B: the whole point — attribution must need NO per-project wiring ──


def test_attribution_needs_no_hook_at_all(world):
    """🔴 RED-B regression, and the acceptance line: ``.git/hooks`` is per-repo, un-versioned, and
    installed by this repo's install.sh into THIS repo only. Live census while writing this: 0
    attribution ledgers across the whole fleet vs 129 ``merge <prefix>/<task>`` reflog entries
    already on disk across 7 projects — i.e. a hook-fed ledger attributed nothing anywhere, while
    the reflog had already recorded every one of those merges with no deployment at all.

    So this asserts the repo has NO hooks whatsoever, has the coordinator merge exactly as it does
    in the other 17 projects, and requires the window to close. If attribution ever regains a
    per-project write step, this test says so.
    """
    hooks_dir = Path(_git(world["main_repo"], "rev-parse", "--absolute-git-dir")) / "hooks"
    for h in hooks_dir.glob("*"):
        h.unlink()
    assert not [h for h in hooks_dir.glob("*") if not h.name.endswith(".sample")]

    _commit(world["wt"], "worker work\n", "C1 wk-b delivery")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    _merge_to_origin_main(world, f"handoff/{TASK}", ff=True)  # a plain `git merge`, nothing else

    assert not list(world["ack"].glob("*.merged.jsonl")), "no ledger is written by anyone"
    d = _close_gate(world, TASK)
    assert d.close_ok is True, f"attribution must not depend on a hook: {d.reason} — {d.detail}"


def test_attribution_survives_a_custom_merge_message(world):
    """The coordinator writes its own ``-m`` message (live: ``merge: 自动关窗默认全项目生效 …``).
    The reflog subject is git's own and is NOT the commit message, so the name survives."""
    _commit(world["wt"], "worker work\n", "C1")
    assert worker_report.main(["--task", TASK, "--project", PROJECT]) == 0
    _git(world["main_repo"], "merge", "--no-ff", f"handoff/{TASK}", "-m", "merge: 中枢自拟的信息")
    _git(world["main_repo"], "push", "--quiet", "origin", "main")

    assert _close_gate(world, TASK).close_ok is True
