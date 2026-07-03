"""F5 tool-contract upgrade — two backward-compatible, purely-additive CLI
conveniences (owner-adopted candidates 1 + 2 from
``dharmaxis/project-files/audits/fable5-gov/f-analysis/report.md`` §F5).

Candidate 1 — per-task context cache: ``precheck`` caches its resolved
``(project, workspace)`` pair keyed by ``--task``; ``audit-run`` /
``audit-disposition`` / ``audit-close`` (via the shared
``codex_audit._resolve_project_workspace``) consult it ONLY when the caller
omits BOTH ``--project`` and ``--workspace``, so a chained
precheck -> audit-run -> audit-disposition -> audit-close invocation for the
SAME ``--task`` need not repeat the triple on every command. An explicit
``--project``/``--workspace`` always wins; no cache (or a stale one) falls
straight through to the pre-existing cwd-default resolution, unchanged.

Candidate 2 — ``audit-disposition --dispositions-file <json array>``: batch
submission of many findings' dispositions in one call, reusing the EXACT same
per-entry shape validator (``validate_disposition_shape``) and atomic
per-task lock the single-flag path uses (via
``codex_audit.append_dispositions_batch``).
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from handoff_fanout import codex_audit, handoff_precheck

PROJECT = "demo"
TASK = "demo-task"


# ─── fixtures (mirrors tests/test_codex_audit_phase_a.py / tests/test_retro.py) ──


@pytest.fixture
def handoff_home(tmp_path, monkeypatch):
    home = tmp_path / "handoff"
    home.mkdir()
    monkeypatch.setenv("HANDOFF_HOME", str(home))
    monkeypatch.delenv("HANDOFF_RETRO_BYPASS", raising=False)
    monkeypatch.delenv("HANDOFF_RETRO_MANDATE", raising=False)
    monkeypatch.delenv("HANDOFF_SAFE_COMMIT_LOCK", raising=False)
    monkeypatch.delenv("HANDOFF_SAFE_COMMIT_BYPASS", raising=False)
    return home


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=ws, check=True)
    (ws / "README.md").write_text("test\n")
    subprocess.run(["git", "add", "README.md"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)
    monkeypatch.chdir(ws)
    return ws


def _head(ws):
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True, check=True
    ).stdout.strip()


def _findings_file(tmp_path, head, fid="F1"):
    findings = {
        "run_index": 1,
        "input_commit": head,
        "original_findings": [{"id": fid, "severity": "P1", "title": "t", "evidence": "e"}],
        "verdict": "fail",
    }
    ffile = tmp_path / f"codex-out-{fid}.json"
    ffile.write_text(json.dumps(findings))
    return ffile


def _fixed_disposition(fid="F1", fh_char="a"):
    return {
        "finding_id": fid,
        "finding_hash": "sha256:" + fh_char * 64,
        "original_severity": "P0",
        "disposition": "fixed",
        "fix_commit": "d" * 40,
    }


# ─── Candidate 1: per-task context cache — library level ────────────────────


def test_write_and_load_task_context_roundtrip(handoff_home, workspace):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_load_task_context_absent_returns_none(handoff_home):
    assert handoff_precheck.load_task_context(TASK) is None


def test_load_task_context_stale_workspace_returns_none(handoff_home, tmp_path):
    ghost = tmp_path / "ghost-ws"
    ghost.mkdir()
    handoff_precheck.write_task_context(TASK, PROJECT, ghost)
    ghost.rmdir()
    assert handoff_precheck.load_task_context(TASK) is None


def test_load_task_context_corrupt_json_returns_none(handoff_home):
    path = handoff_precheck._task_context_path(TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json")
    assert handoff_precheck.load_task_context(TASK) is None


def test_load_task_context_bad_project_slug_returns_none(handoff_home, workspace):
    # a corrupt/tampered cache carrying a non-slug project must never resolve —
    # mirrors the codex R1 P0 "no path-traversal via project" invariant.
    path = handoff_precheck._task_context_path(TASK)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"project": "../escape", "workspace": str(workspace)}))
    assert handoff_precheck.load_task_context(TASK) is None


def test_write_task_context_never_creates_top_level_project_dir(handoff_home, workspace):
    """The cache is a single FLAT file directly under $HANDOFF_HOME, not a new
    top-level directory — so it never shows up as a bogus "project" in the
    existing home.iterdir()-based project-enumeration loops (worktree list /
    reclaim / watchdog / gc-singlepane / dump / prune)."""
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    # write_task_context touches NOTHING but the flat cache file — no project
    # directory gets created as a side effect of caching context.
    top_level_dirs = [p.name for p in handoff_home.iterdir() if p.is_dir()]
    assert top_level_dirs == []
    top_level_files = [p.name for p in handoff_home.iterdir() if p.is_file()]
    assert top_level_files == [f".task-context.{TASK}.json"]


# ─── Candidate 1: precheck writes + reads its own cache ─────────────────────


def test_precheck_writes_context_on_explicit_args(handoff_home, workspace):
    rc = handoff_precheck.main(
        ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace)]
    )
    assert rc == 0
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


def test_precheck_reads_own_context_when_args_omitted(
    handoff_home, workspace, tmp_path, monkeypatch
):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    # cwd is deliberately NOT workspace — if the cache were ignored this would
    # default to the WRONG project (basename of `elsewhere`), proving the cache
    # (not a coincidental cwd match) is what resolved this call.
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    out = handoff_home / PROJECT / "precheck" / f"{TASK}.retro.evidence.json"
    rc = handoff_precheck.main(["--task", TASK, "--output", str(out)])
    assert rc == 0
    body = json.loads(out.read_text())
    assert body["project"] == PROJECT


def test_precheck_no_context_and_no_args_falls_back_to_cwd_default(handoff_home, workspace):
    # No cache written; `workspace` fixture already chdir'd into `ws`. Must be
    # BYTE-IDENTICAL to pre-candidate-1 behavior: project defaults to
    # basename(cwd) — no new error, no new silent guess.
    out = handoff_home / workspace.name / "precheck" / f"{TASK}.retro.evidence.json"
    rc = handoff_precheck.main(["--task", TASK, "--output", str(out)])
    assert rc == 0
    body = json.loads(out.read_text())
    assert body["project"] == workspace.name


def test_precheck_explicit_args_override_context(handoff_home, workspace, tmp_path):
    other_ws = tmp_path / "other-ws"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    rc = handoff_precheck.main(
        ["--task", TASK, "--project", PROJECT, "--workspace", str(workspace)]
    )
    assert rc == 0
    # explicit args win AND refresh the cache to the correct pair.
    assert handoff_precheck.load_task_context(TASK) == (PROJECT, workspace)


# ─── Candidate 1: audit-run / audit-disposition consult the cache ───────────


def test_audit_run_uses_context_when_args_omitted(handoff_home, workspace, tmp_path, monkeypatch):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    other_cwd = tmp_path / "elsewhere2"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    ffile = _findings_file(tmp_path, _head(workspace))
    rc = codex_audit.main_audit_run(
        ["--task", TASK, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    assert codex_audit.findings_path(PROJECT, TASK, 1).exists()


def test_audit_run_no_context_falls_back_to_cwd_default(handoff_home, workspace, tmp_path):
    # Unchanged pre-candidate-1 behavior when neither a cache nor explicit
    # --project/--workspace exist.
    ffile = _findings_file(tmp_path, _head(workspace))
    rc = codex_audit.main_audit_run(
        ["--task", TASK, "--run-index", "1", "--findings-file", str(ffile)]
    )
    assert rc == 0
    assert codex_audit.findings_path(workspace.name, TASK, 1).exists()


def test_audit_run_explicit_args_override_context(handoff_home, workspace, tmp_path):
    other_ws = tmp_path / "other-ws3"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    ffile = _findings_file(tmp_path, _head(workspace))
    rc = codex_audit.main_audit_run(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--run-index",
            "1",
            "--findings-file",
            str(ffile),
        ]
    )
    assert rc == 0
    assert codex_audit.findings_path(PROJECT, TASK, 1).exists()
    assert not codex_audit.findings_path("wrong-project", TASK, 1).exists()


def test_audit_disposition_uses_context_when_args_omitted(
    handoff_home, workspace, tmp_path, monkeypatch
):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    other_cwd = tmp_path / "elsewhere3"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--finding-id",
            "F1",
            "--finding-hash",
            "sha256:" + "a" * 64,
            "--original-severity",
            "P0",
            "--disposition",
            "fixed",
            "--fix-commit",
            "d" * 40,
        ]
    )
    assert rc == 0
    assert len(codex_audit.load_dispositions(PROJECT, TASK)) == 1


# ─── Candidate 1: direct unit coverage of the shared resolver (also covers the
# audit-close call site without standing up its heavier retro/worktree rig) ──


def test_resolve_project_workspace_context_priority(handoff_home, workspace):
    handoff_precheck.write_task_context(TASK, PROJECT, workspace)
    args = SimpleNamespace(task=TASK, project=None, workspace=None)
    assert codex_audit._resolve_project_workspace(args) == (PROJECT, workspace)


def test_resolve_project_workspace_explicit_wins_over_context(handoff_home, workspace, tmp_path):
    other_ws = tmp_path / "other-ws4"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    args = SimpleNamespace(task=TASK, project=PROJECT, workspace=str(workspace))
    project, ws = codex_audit._resolve_project_workspace(args)
    assert project == PROJECT
    assert ws == workspace.resolve()


def test_resolve_project_workspace_no_context_cwd_default(handoff_home, workspace):
    args = SimpleNamespace(task=TASK, project=None, workspace=None)
    project, ws = codex_audit._resolve_project_workspace(args)
    assert project == workspace.name
    assert ws == workspace.resolve()


def test_resolve_project_workspace_partial_explicit_skips_context(
    handoff_home, workspace, tmp_path
):
    """Giving ONLY --project (still omitting --workspace) must ALSO skip the cache —
    matches the pre-existing "any explicit flag defaults the other via cwd" behavior,
    not a half-cached hybrid."""
    other_ws = tmp_path / "other-ws5"
    other_ws.mkdir()
    handoff_precheck.write_task_context(TASK, "wrong-project", other_ws)
    args = SimpleNamespace(task=TASK, project=PROJECT, workspace=None)
    project, ws = codex_audit._resolve_project_workspace(args)
    assert project == PROJECT
    assert ws == workspace.resolve()  # cwd default, NOT other_ws from the cache


# ─── Candidate 2: audit-disposition --dispositions-file batch mode ──────────


def test_audit_disposition_batch_success(handoff_home, workspace):
    batch = [
        _fixed_disposition("F1", "a"),
        {
            "finding_id": "F2",
            "finding_hash": "sha256:" + "b" * 64,
            "original_severity": "P2",
            "disposition": "deferred",
            "scope_ruling": "docs/scope.md",
        },
    ]
    bfile = workspace / "dispositions.json"
    bfile.write_text(json.dumps(batch))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 0
    recorded = codex_audit.load_dispositions(PROJECT, TASK)
    assert len(recorded) == 2
    assert {d["finding_id"] for d in recorded} == {"F1", "F2"}


def test_audit_disposition_batch_preserves_prior_dispositions(handoff_home, workspace):
    # append_disposition (single mode) already wrote F0; the batch call must ADD to
    # it, not clobber it (load-append-write, same invariant as single mode).
    codex_audit.append_disposition(PROJECT, TASK, _fixed_disposition("F0", "0"))
    bfile = workspace / "dispositions.json"
    bfile.write_text(json.dumps([_fixed_disposition("F1", "a")]))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 0
    ids = {d["finding_id"] for d in codex_audit.load_dispositions(PROJECT, TASK)}
    assert ids == {"F0", "F1"}


def test_audit_disposition_batch_missing_file(handoff_home, workspace):
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(workspace / "does-not-exist.json"),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_bad_json(handoff_home, workspace):
    bfile = workspace / "bad.json"
    bfile.write_text("{not valid json")
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_not_a_list_rejected(handoff_home, workspace):
    bfile = workspace / "not-a-list.json"
    bfile.write_text(json.dumps({"finding_id": "F1"}))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_empty_array_rejected(handoff_home, workspace):
    bfile = workspace / "empty.json"
    bfile.write_text("[]")
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_and_single_flag_conflict(handoff_home, workspace):
    bfile = workspace / "one.json"
    bfile.write_text(json.dumps([_fixed_disposition("F1", "a")]))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
            "--finding-id",
            "F1",  # single-mode flag ALSO given — must be a hard error, not file-wins
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_invalid_entry_aborts_whole_batch(handoff_home, workspace):
    batch = [
        _fixed_disposition("F1", "a"),
        {
            "finding_id": "F2",
            "finding_hash": "sha256:" + "b" * 64,
            "original_severity": "P0",
            "disposition": "fixed",
            # MISSING fix_commit — shape-invalid per validate_disposition_shape
        },
    ]
    bfile = workspace / "bad-entry.json"
    bfile.write_text(json.dumps(batch))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    # NOTHING partially written — not even the valid F1 entry that preceded F2.
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_unknown_field_rejected(handoff_home, workspace):
    # owner_override_ref is read by validate_disposition_shape but NOT exposed by any
    # single-mode CLI flag — batch mode must not grant it as a side door.
    batch = [
        {
            "finding_id": "F1",
            "finding_hash": "sha256:" + "a" * 64,
            "original_severity": "P0",
            "disposition": "owner_override",
            "owner_ack_token": "tok",
            "owner_override_ref": "docs/x.md",
        }
    ]
    bfile = workspace / "unknown-field.json"
    bfile.write_text(json.dumps(batch))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_batch_entry_not_an_object_rejected(handoff_home, workspace):
    bfile = workspace / "entry-not-object.json"
    bfile.write_text(json.dumps([_fixed_disposition("F1", "a"), "not-an-object"]))
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--dispositions-file",
            str(bfile),
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


# ─── Candidate 2: single-flag mode stays byte-identical ─────────────────────


def test_audit_disposition_single_mode_unchanged(handoff_home, workspace):
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--finding-id",
            "F1",
            "--finding-hash",
            "sha256:" + "a" * 64,
            "--original-severity",
            "P0",
            "--disposition",
            "fixed",
            "--fix-commit",
            "d" * 40,
        ]
    )
    assert rc == 0
    assert len(codex_audit.load_dispositions(PROJECT, TASK)) == 1


def test_audit_disposition_single_mode_missing_required_clean_error(handoff_home, workspace):
    # Pre-candidate-2, argparse's own required=True raised SystemExit(2) for this;
    # candidate 2 moves the check to code (required flags now default=None so batch
    # mode can leave them unset) — a NEW error shape, but ONLY for an invocation that
    # was already failing before (never a regression for any call that used to
    # succeed, since a successful single-mode call always supplied all 4).
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--workspace",
            str(workspace),
            "--finding-id",
            "F1",
            # missing --finding-hash / --original-severity / --disposition
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_audit_disposition_single_mode_bad_shape_still_rejected(handoff_home, workspace):
    # Regression guard for the exact pre-existing test_cli_audit_disposition_rejects_bad_shape
    # case (disposition=fixed with no --fix-commit) — single mode must still route through
    # append_disposition (not append_dispositions_batch's "item 0:"-prefixed message) so the
    # error text is byte-identical to before candidate 2.
    rc = codex_audit.main_audit_disposition(
        [
            "--task",
            TASK,
            "--project",
            PROJECT,
            "--finding-id",
            "F1",
            "--finding-hash",
            "sha256:" + "a" * 64,
            "--original-severity",
            "P0",
            "--disposition",
            "fixed",
        ]
    )
    assert rc == 1
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


# ─── Candidate 2: append_dispositions_batch — library level atomicity ───────


def test_append_dispositions_batch_atomic_all_or_nothing(handoff_home):
    good = _fixed_disposition("F1", "a")
    bad = {"finding_id": "F2"}  # missing required fields
    with pytest.raises(ValueError, match=r"^item 1: "):
        codex_audit.append_dispositions_batch(PROJECT, TASK, [good, bad])
    assert codex_audit.load_dispositions(PROJECT, TASK) == []


def test_append_dispositions_batch_writes_all_in_one_shot(handoff_home):
    entries = [
        _fixed_disposition("F1", "a"),
        {
            "finding_id": "F2",
            "finding_hash": "sha256:" + "b" * 64,
            "original_severity": "P2",
            "disposition": "deferred",
            "scope_ruling": "docs/s.md",
        },
    ]
    result = codex_audit.append_dispositions_batch(PROJECT, TASK, entries)
    assert result == entries
    assert codex_audit.load_dispositions(PROJECT, TASK) == entries


def test_check_dispositions_file_entry_rejects_non_dict():
    assert codex_audit._check_dispositions_file_entry("nope") == "must be a JSON object"


def test_check_dispositions_file_entry_rejects_unknown_field():
    err = codex_audit._check_dispositions_file_entry({"finding_id": "F1", "bogus": 1})
    assert err is not None
    assert "bogus" in err


def test_check_dispositions_file_entry_accepts_known_fields():
    assert codex_audit._check_dispositions_file_entry(_fixed_disposition()) is None
