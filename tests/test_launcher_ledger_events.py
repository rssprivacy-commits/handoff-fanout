"""HF-v2 1b-2 — launcher bash write points → shadow event ledger (integration).

Drives the REAL ``install/auto-continue.sh`` (spawn loop enabled, stubs for open/code/
osascript — the test_accessibility_preflight.py harness pattern) against an ISOLATED
``HANDOFF_ROOT``, with ``HANDOFF_LEDGER_BIN`` pointing at the REAL ``handoff`` CLI (a
thin stub exec'ing ``python -m handoff_fanout`` with this checkout's ``src`` on
PYTHONPATH). Asserts the brief §3 contract end-to-end:

  * a dispatched task double-writes committed-events into
    ``$HANDOFF_ROOT/<project>/ledger/events.jsonl`` with ``source: "bash-launcher"`` —
    queue.uri delete + launched create (the atomic mv pair), then ack.spawned /
    ack.submitted from the write_ack chokepoint;
  * the open-URI-failure path emits the mv-BACK pair (launched delete + queue.uri
    create) and NO event for the ``.failed`` ack (non-kind);
  * fail-open: a missing ledger CLI changes NOTHING about the primary flow (acks/mv
    identical, just no ledger);
  * the ledger_shadow_projects gate is the launcher-side free switch (not opted in →
    CLI refuses → no events, primary flow identical);
  * HANDOFF_HOME is injected by the launcher itself (= $HANDOFF_ROOT) — a conflicting
    outer HANDOFF_HOME (decoy) must NOT capture the events.

NEVER touches the live ~/.claude-handoff (isolated tmp HANDOFF_ROOT; no real spawn).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "install" / "auto-continue.sh"
SRC_DIR = REPO_ROOT / "src"

PROJECT = "demo"
TASK = "demo-task"


def _hash16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _recording_stub(path: Path, sink: Path, *, exit_code: int = 0) -> None:
    path.write_text(
        f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{sink}"\nexit {exit_code}\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _osascript_stub(path: Path, sink: Path) -> None:
    """Answers the frontmost probe with "Code", the warm atomic submit ("on run argv",
    must precede the frontmost case — the atomic script contains both substrings) with
    "sent", and swallows bare keystrokes (exit 0) — the warm-path happy shape (see
    test_accessibility_preflight.py)."""
    path.write_text(
        "#!/bin/bash\n"
        'args="$*"\n'
        f'printf "%s\\n" "$args" >> "{sink}"\n'
        'case "$args" in\n'
        '  *"UI elements enabled"*) echo "true" ;;\n'
        '  *"on run argv"*) echo "sent" ;;\n'
        '  *"frontmost is true"*) echo "Code" ;;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _real_handoff_stub(path: Path) -> None:
    """The REAL CLI: exec this test run's interpreter with the checkout's src on
    PYTHONPATH — `handoff ledger append …` ⇒ `python -m handoff_fanout ledger append …`."""
    path.write_text(
        "#!/bin/bash\n"
        f'export PYTHONPATH="{SRC_DIR}"\n'
        f'exec "{sys.executable}" -m handoff_fanout "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _setup(tmp_path: Path, *, shadow_projects: list[str] | None = None) -> dict:
    home = tmp_path / "handoff-root"
    queue = home / PROJECT / "queue"
    queue.mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    uri_body = f"WORKSPACE={ws}\nURI=vscode://test/{TASK}\n"
    (queue / f"{TASK}.uri").write_text(uri_body, encoding="utf-8")
    # the ledger gate (the launcher-side free switch) lives in $HANDOFF_ROOT/config.json
    projects = [PROJECT] if shadow_projects is None else shadow_projects
    (home / "config.json").write_text(
        json.dumps({"ledger_shadow_projects": projects}), encoding="utf-8"
    )
    # skip window placement + winlist entirely (hermetic + fast; both are best-effort)
    (home / ".window-placement-off").touch()

    stub_dir = tmp_path / "stubs"
    stub_dir.mkdir()
    open_stub = stub_dir / "open"
    code_stub = stub_dir / "code"
    osa_stub = stub_dir / "osascript"
    _recording_stub(open_stub, tmp_path / "open.log")
    _recording_stub(code_stub, tmp_path / "code.log")
    _osascript_stub(osa_stub, tmp_path / "osa.log")
    lock_stub = stub_dir / "lockprobe"
    lock_stub.write_text("#!/bin/bash\necho unlocked\n", encoding="utf-8")
    lock_stub.chmod(0o755)
    handoff_stub = stub_dir / "handoff"
    _real_handoff_stub(handoff_stub)

    decoy_home = tmp_path / "decoy-home"  # a conflicting outer HANDOFF_HOME
    decoy_home.mkdir()

    env = dict(os.environ)
    env.update(
        {
            "HANDOFF_ROOT": str(home),
            "HANDOFF_LOCK_CHECK_CMD": str(lock_stub),
            "HANDOFF_OPEN_CMD": str(open_stub),
            "HANDOFF_CODE_BIN": str(code_stub),
            "HANDOFF_OSASCRIPT_CMD": str(osa_stub),
            "HANDOFF_SKIP_SPAWN": "0",
            "HANDOFF_VSCODE_CHECK": "0",
            "HANDOFF_AUTOCLOSE_ENABLED": "0",
            "HANDOFF_LEDGER_BIN": str(handoff_stub),
            "HANDOFF_WINLIST": str(tmp_path / "no-such-winlist"),
            "HANDOFF_PRESS_GAP": "0.05",
            # PIN the submit path: the outer shell env may carry HANDOFF_PRESS_NOW=0
            # (the live plist runs the legacy gated submit) — the default here is the
            # press-now path; test_gated_submit_path_also_ledgers pins 0 explicitly.
            "HANDOFF_PRESS_NOW": "1",
            # the launcher must inject HANDOFF_HOME=$HANDOFF_ROOT itself — this decoy
            # proves it (events must never land here)
            "HANDOFF_HOME": str(decoy_home),
            # pin the drift guard to the script-under-test (hermetic — see
            # test_accessibility_preflight.py's identical pin)
            "HANDOFF_CANON_SRC": str(SCRIPT),
        }
    )
    return {"env": env, "home": home, "queue": queue, "decoy": decoy_home, "uri_body": uri_body}


def _run(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120
    )


def _events(home: Path) -> list[dict]:
    path = home / PROJECT / "ledger" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ─── happy path: mv pair + write_ack chokepoint, all source=bash-launcher ─────────


def test_dispatch_emits_uri_delete_launched_create_spawned_submitted(tmp_path: Path) -> None:
    ctx = _setup(tmp_path)
    result = _run(ctx["env"])
    assert result.returncode == 0, result.stderr

    home = ctx["home"]
    ack = home / PROJECT / "ack"
    assert (ack / f"{TASK}.spawned").exists()
    assert (ack / f"{TASK}.submitted").exists()
    launched = list((home / PROJECT / "launched").glob(f"{TASK}-*.txt"))
    assert len(launched) == 1
    assert not (ctx["queue"] / f"{TASK}.uri").exists()

    events = _events(home)
    assert [(e["kind"], e["op"]) for e in events] == [
        ("queue.uri", "delete"),
        ("launched", "create"),
        ("ack.spawned", "create"),
        ("ack.submitted", "create"),
    ], events
    for e in events:
        assert e["source"] == "bash-launcher"
        assert e["writer"] == "auto-continue.sh"
        assert e["task"] == TASK
        assert e["schema"] == 1

    uri_hash = _hash16(ctx["uri_body"].encode("utf-8"))
    assert events[0]["delete_reason"] == "mv-to-launched(dispatch-claim)"
    assert events[0]["content_hash"] == uri_hash  # pre-mv tombstone hash
    assert events[0]["sidecar_relpath"] == f"{PROJECT}/queue/{TASK}.uri"
    assert events[1]["content_hash"] == uri_hash  # mv preserves bytes
    assert events[1]["sidecar_relpath"] == f"{PROJECT}/launched/{launched[0].name}"
    # the ack events hash the ack file exactly as written
    assert events[2]["content_hash"] == _hash16((ack / f"{TASK}.spawned").read_bytes())
    assert events[3]["content_hash"] == _hash16((ack / f"{TASK}.submitted").read_bytes())

    # HANDOFF_HOME injection: the decoy outer home must have captured NOTHING
    assert not (ctx["decoy"] / PROJECT).exists()
    # and the launcher-written events are machine provenance, not manual forgeries
    from handoff_fanout import ledger as _ledger  # PYTHONPATH=src in the pytest run

    report = _ledger.verify(home, PROJECT, TASK)
    assert report["manual_events"] == 0


def test_open_uri_failure_emits_mv_back_pair_and_no_failed_ack_event(tmp_path: Path) -> None:
    ctx = _setup(tmp_path)
    env = ctx["env"]
    env["HANDOFF_OPEN_CMD"] = "/usr/bin/false"  # open URI fails → restore path
    result = _run(env)
    assert result.returncode == 0, result.stderr

    home = ctx["home"]
    # primary flow: .uri restored, failed ack written, launched/ empty again
    assert (ctx["queue"] / f"{TASK}.uri").exists()
    assert (home / PROJECT / "ack" / f"{TASK}.failed").exists()
    assert list((home / PROJECT / "launched").glob(f"{TASK}-*.txt")) == []

    events = _events(home)
    assert [(e["kind"], e["op"]) for e in events] == [
        ("queue.uri", "delete"),
        ("launched", "create"),
        ("launched", "delete"),      # mv-back tombstone
        ("queue.uri", "create"),     # restored intent
    ], events
    assert events[2]["delete_reason"] == "mv-back-to-queue(open-uri-failed)"
    # .failed is NOT a census kind — no ack event of any sort
    assert not any(e["kind"].startswith("ack.") for e in events)
    # replay folds last-write-wins: queue.uri exists again, launched deleted
    from handoff_fanout import ledger as _ledger

    state, torn, corrupt = _ledger.replay(home, PROJECT)
    assert torn is False and corrupt == 0
    assert state[f"{PROJECT}/queue/{TASK}.uri"]["exists"] is True
    assert state[f"{PROJECT}/launched/{events[1]['sidecar_relpath'].split('/')[-1]}"]["exists"] is False


# ─── 1b-2 fix2 P2-3: HANDOFF_TIMEOUT_CMD override `-k` support is probed, not assumed ─


def _busybox_timeout_stub(path: Path, sink: Path) -> None:
    """A timeout binary that does NOT know `-k` (busybox-style): usage-errors on it,
    otherwise consumes the duration and execs the command."""
    path.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" >> "{sink}"\n'
        'if [ "$1" = "-k" ]; then echo "timeout: invalid option -- k" >&2; exit 1; fi\n'
        "shift\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _gnu_timeout_stub(path: Path, sink: Path) -> None:
    """A timeout binary that supports `-k <sec>` (GNU/BSD-style)."""
    path.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" >> "{sink}"\n'
        'if [ "$1" = "-k" ]; then shift 2; fi\n'
        "shift\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_ledger_append_falls_back_flagless_when_timeout_override_lacks_dash_k(
    tmp_path: Path,
) -> None:
    """An operator-supplied HANDOFF_TIMEOUT_CMD without `-k` support must NOT silently
    kill every append (`|| true` hides the failure — the ledger channel would die with
    no alarm): the launcher probes once and falls back to a flagless bounded call."""
    ctx = _setup(tmp_path)
    env = ctx["env"]
    sink = tmp_path / "timeout-args.log"
    stub = tmp_path / "stubs" / "busybox-timeout"
    _busybox_timeout_stub(stub, sink)
    env["HANDOFF_TIMEOUT_CMD"] = str(stub)

    result = _run(env)
    assert result.returncode == 0, result.stderr

    # the ledger channel SURVIVED the -k-less override: full event set landed
    events = _events(ctx["home"])
    assert [(e["kind"], e["op"]) for e in events] == [
        ("queue.uri", "delete"),
        ("launched", "create"),
        ("ack.spawned", "create"),
        ("ack.submitted", "create"),
    ], events

    calls = sink.read_text(encoding="utf-8").splitlines()
    probes = [c for c in calls if c.startswith("-k 1 1 ")]
    appends = [c for c in calls if "ledger append" in c]
    assert len(probes) == 1  # probed exactly once per process, not per append
    assert appends and all(not c.startswith("-k") for c in appends)  # flagless fallback


def test_ledger_append_uses_dash_k_when_timeout_override_supports_it(
    tmp_path: Path,
) -> None:
    """With a `-k`-capable override the hardened TERM→KILL contract is kept (probe
    passes → every real append carries `-k 3`)."""
    ctx = _setup(tmp_path)
    env = ctx["env"]
    sink = tmp_path / "timeout-args.log"
    stub = tmp_path / "stubs" / "gnu-timeout"
    _gnu_timeout_stub(stub, sink)
    env["HANDOFF_TIMEOUT_CMD"] = str(stub)

    result = _run(env)
    assert result.returncode == 0, result.stderr
    events = _events(ctx["home"])
    assert len(events) == 4, events

    calls = sink.read_text(encoding="utf-8").splitlines()
    appends = [c for c in calls if "ledger append" in c]
    assert appends and all(c.startswith("-k 3 ") for c in appends)


def test_gated_submit_path_also_ledgers_ack_submitted(tmp_path: Path) -> None:
    """HANDOFF_PRESS_NOW=0 (the LIVE plist's configuration — legacy window-guarded warm
    submit) must produce the exact same ledger shape: the instrumentation lives in the
    write_ack CHOKEPOINT, not in any one submit path."""
    ctx = _setup(tmp_path)
    env = ctx["env"]
    env["HANDOFF_PRESS_NOW"] = "0"  # the stub's atomic "on run argv" case answers "sent"
    result = _run(env)
    assert result.returncode == 0, result.stderr

    home = ctx["home"]
    assert (home / PROJECT / "ack" / f"{TASK}.submitted").exists()
    events = _events(home)
    assert [(e["kind"], e["op"]) for e in events] == [
        ("queue.uri", "delete"),
        ("launched", "create"),
        ("ack.spawned", "create"),
        ("ack.submitted", "create"),
    ], events


# ─── fail-open + gate negative assertions ─────────────────────────────────────────


def test_missing_ledger_cli_changes_nothing_about_primary_flow(tmp_path: Path) -> None:
    ctx = _setup(tmp_path)
    env = ctx["env"]
    env["HANDOFF_LEDGER_BIN"] = str(tmp_path / "definitely" / "not" / "handoff")
    result = _run(env)
    assert result.returncode == 0, result.stderr

    home = ctx["home"]
    assert (home / PROJECT / "ack" / f"{TASK}.spawned").exists()
    assert (home / PROJECT / "ack" / f"{TASK}.submitted").exists()
    assert len(list((home / PROJECT / "launched").glob(f"{TASK}-*.txt"))) == 1
    assert not (ctx["queue"] / f"{TASK}.uri").exists()
    assert _events(home) == []  # no CLI → no events → and nothing else changed


def test_project_not_in_shadow_list_refuses_quietly(tmp_path: Path) -> None:
    """The ledger_shadow_projects gate IS the launcher-side kill switch: not opted in →
    the CLI refuses (exit 1, swallowed) → no events, primary flow byte-identical."""
    ctx = _setup(tmp_path, shadow_projects=["some-other-project"])
    result = _run(ctx["env"])
    assert result.returncode == 0, result.stderr

    home = ctx["home"]
    assert (home / PROJECT / "ack" / f"{TASK}.spawned").exists()
    assert (home / PROJECT / "ack" / f"{TASK}.submitted").exists()
    assert _events(home) == []
    assert not (home / PROJECT / "ledger").exists()


# ─── the bash-level fail-open suite (hung CLI boundedness etc.) ───────────────────


def test_bash_failopen_suite() -> None:
    """Wraps tests/test_launcher_ledger_failopen.sh (the awk-extracted-function suite:
    missing/hung/refusing CLI, argv contract, 覆写→update, failed=non-kind, hash16
    parity) into the pytest run so it cannot silently rot."""
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "tests" / "test_launcher_ledger_failopen.sh")],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
