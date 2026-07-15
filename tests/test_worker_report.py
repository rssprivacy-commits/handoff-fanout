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


def _merge_to_origin_main(world: dict, branch: str) -> None:
    """What the coordinator does after a GREEN audit: land the worker's branch on origin/main.

    THE non-forgeable half of the design invariant — a worker cannot do this (red-line #3: a push
    to main needs a GREEN pre-push audit-check), which is why "on origin/main" stands in for
    "audited" at close time.
    """
    _git(world["origin"], "fetch", str(world["main_repo"]), branch)
    _git(world["origin"], "merge", "--ff-only", "FETCH_HEAD")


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

    # The counterfactual that makes 闸 B load-bearing rather than decorative: had the binding been
    # written (design v2, pre-闸-B), merging task A would have closed task B's window.
    (world["ack"] / f"{TASK}.head.json").write_text(json.dumps({"task": TASK, "head_sha": ca}))
    _merge_to_origin_main(world, f"handoff/{OTHER}")
    assert _close_gate(world, TASK).close_ok is True  # ← the harm 闸 B prevents


def test_detached_head_on_another_tasks_commit_is_also_refused(world):
    """Same theft, gentler shape: B leaves its own branch alone and just checks out A's commit."""
    ca = _commit(world["wt_other"], "wk-a work\n", "CA wk-a delivery")
    _commit(world["wt"], "b work\n", "C1 wk-b own work")
    _git(world["wt"], "checkout", "--quiet", "--detach", ca)

    v = worker_report.evaluate_binding(world["cfg"], PROJECT, TASK)
    assert v.ok is False
    assert v.reason == "cross-task-reachable", f"{v.reason}: {v.detail}"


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
