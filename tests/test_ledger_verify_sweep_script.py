"""install/ledger-verify-sweep.sh — HF-v2 Phase 1b hourly ``handoff ledger verify --all``
advisory sweep. Manual-invocation integration tests (DoD §1.3: "你只交付脚本本身 +
单元/集成测试证明它在被手动调用时行为正确") — a fake ``handoff``/``osascript`` on PATH
lets the script's counter/notification logic be driven deterministically without a real
ledger or a real notification popping up on the machine running the suite.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "install" / "ledger-verify-sweep.sh"


def _write_shadow_config(home: Path, projects: list[str]) -> None:
    """Write ``$HANDOFF_HOME/config.json`` with a ``ledger_shadow_projects`` list — the
    sweep's scope. The sweep ONLY touches these projects; an absent/empty list ⇒ no-op
    (P1-2: it must NOT fall back to iterating every top-level dir under $HANDOFF_HOME)."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(
        json.dumps({"ledger_shadow_projects": projects}), encoding="utf-8"
    )


def _make_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _fake_bin_dir(tmp_path: Path, *, handoff_output: str, handoff_rc: int = 0) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    output_file = tmp_path / "fake_handoff_output.json"
    output_file.write_text(handoff_output, encoding="utf-8")
    _make_exec(
        bindir / "handoff",
        f"""#!/bin/bash
if [ "$1" = "ledger" ] && [ "$2" = "verify" ]; then
  cat {output_file}
  exit {handoff_rc}
fi
exit 0
""",
    )
    osa_log = tmp_path / "osascript.log"
    _make_exec(
        bindir / "osascript",
        f"""#!/bin/bash
echo "CALLED: $*" >> {osa_log}
exit 0
""",
    )
    return bindir


def _run_sweep(tmp_path: Path, home: Path, bindir: Path, **env_overrides) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HANDOFF_HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["LEDGER_SWEEP_TIMEOUT"] = "5"
    env.update(env_overrides)
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )


def _counter_path(home: Path, project: str) -> Path:
    return home / project / "ledger-state" / "verify-sweep-degraded-count"


def test_sweep_script_is_valid_bash() -> None:
    rc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr


def test_sweep_shebang_is_bash_not_zsh() -> None:
    """1b-2 部署前隐患修 #1 regression pin: zsh sources ~/.zshenv on EVERY invocation and
    the owner's ~/.zshenv unconditionally exports HANDOFF_HOME — a zsh shebang silently
    overrides a caller-supplied custom home (test isolation / any non-live invocation).
    bash reads no rc files non-interactively."""
    first = SCRIPT.read_text(encoding="utf-8").splitlines()[0]
    assert first == "#!/bin/bash", first


def test_sweep_notify_falls_back_to_stdout_without_osascript(tmp_path: Path) -> None:
    """1b-2 部署前隐患修 #2: on a host without osascript (Linux/no-GUI) the DEGRADED
    notification must degrade to a stdout warning — never vanish silently. Driven via
    the LEDGER_SWEEP_OSASCRIPT env override (a name that resolves nowhere), so the real
    /usr/bin/osascript on a mac test host is never consulted (no popup)."""
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    _write_shadow_config(home, ["proj"])
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')
    osa_log = tmp_path / "osascript.log"

    result = None
    for _ in range(3):
        result = _run_sweep(
            tmp_path, home, bindir, LEDGER_SWEEP_OSASCRIPT="definitely-not-osascript-xyz"
        )
        assert result.returncode == 0, result.stderr

    assert result is not None
    assert "notify: proj DEGRADED x3" in result.stdout
    assert "stdout fallback" in result.stdout
    assert not osa_log.exists(), "the PATH osascript stub must NOT be consulted when the override is set"


def test_sweep_launchd_plist_artifact_is_deliverable() -> None:
    """§2.6: the delivered (NOT installed) launchd plist parses, runs the sweep via
    /bin/bash (the shebang fix's twin), and pins an ABSOLUTE HANDOFF_BIN (launchd's
    minimal PATH has no handoff console-script — a bare name would make the hourly
    daemon silently no-op on its own `command -v` fail-safe)."""
    plist = SCRIPT.parent / "dharmaxis.ledger-verify-sweep.plist"
    assert plist.exists()
    body = plist.read_text(encoding="utf-8")
    assert "<string>/bin/bash</string>" in body
    assert "ledger-verify-sweep.sh" in body
    assert "<key>HANDOFF_BIN</key>" in body
    assert "<string>/opt/homebrew/Caskroom/miniforge/base/bin/handoff</string>" in body
    plutil = Path("/usr/bin/plutil")
    if plutil.exists():  # macOS host — actually lint it
        rc = subprocess.run([str(plutil), "-lint", str(plist)], capture_output=True, text=True)
        assert rc.returncode == 0, rc.stdout + rc.stderr


def test_sweep_notifies_after_three_consecutive_degraded_runs(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    _write_shadow_config(home, ["proj"])
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')
    osa_log = tmp_path / "osascript.log"

    for i in range(1, 4):
        result = _run_sweep(tmp_path, home, bindir)
        assert result.returncode == 0, result.stderr
        assert _counter_path(home, "proj").read_text().strip() == str(i)

    assert osa_log.exists(), "expected exactly one notification after the 3rd consecutive DEGRADED"
    assert osa_log.read_text().count("CALLED:") == 1

    # a 4th consecutive DEGRADED run is inside the re-notify interval (default 24) —
    # no hourly spam; the sustained-alert repeat is pinned by the renotify test below.
    _run_sweep(tmp_path, home, bindir)
    assert _counter_path(home, "proj").read_text().strip() == "4"
    assert osa_log.read_text().count("CALLED:") == 1


def test_sweep_renotifies_on_sustained_degraded_at_interval(tmp_path: Path) -> None:
    """1b-2 fix1 P1-C: the pre-fix `-eq` rang exactly ONCE per saturation — under a
    permanently-DEGRADED project every LATER real drift was silent forever. Sustained-
    alert semantics: first ring at the threshold (run 3), then one repeat every
    $LEDGER_SWEEP_RENOTIFY_EVERY further consecutive DEGRADED runs (here 2 ⇒ runs 5, 7),
    still silent in between (runs 4, 6), and a clean run resets the cycle."""
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    _write_shadow_config(home, ["proj"])
    degraded = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')
    osa_log = tmp_path / "osascript.log"

    expected_rings = {1: 0, 2: 0, 3: 1, 4: 1, 5: 2, 6: 2, 7: 3}
    for run, rings in expected_rings.items():
        result = _run_sweep(tmp_path, home, degraded, LEDGER_SWEEP_RENOTIFY_EVERY="2")
        assert result.returncode == 0, result.stderr
        got = osa_log.read_text().count("CALLED:") if osa_log.exists() else 0
        assert got == rings, f"run {run}: expected {rings} rings, got {got}"

    # clean run resets the counter — the NEXT saturation rings at the threshold again.
    # (_fake_bin_dir stubs share ONE output file — re-create to flip the verdict back.)
    clean = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": false}')
    _run_sweep(tmp_path, home, clean, LEDGER_SWEEP_RENOTIFY_EVERY="2")
    assert _counter_path(home, "proj").read_text().strip() == "0"
    degraded = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')
    for _ in range(3):
        _run_sweep(tmp_path, home, degraded, LEDGER_SWEEP_RENOTIFY_EVERY="2")
    assert osa_log.read_text().count("CALLED:") == 4


def test_sweep_resets_counter_on_clean_run(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    _write_shadow_config(home, ["proj"])
    degraded_bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')
    _run_sweep(tmp_path, home, degraded_bindir)
    _run_sweep(tmp_path, home, degraded_bindir)
    assert _counter_path(home, "proj").read_text().strip() == "2"

    clean_bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": false}')
    _run_sweep(tmp_path, home, clean_bindir)

    assert _counter_path(home, "proj").read_text().strip() == "0"


def test_sweep_treats_failed_verify_call_as_degraded_signal(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    _write_shadow_config(home, ["proj"])
    bindir = _fake_bin_dir(tmp_path, handoff_output="", handoff_rc=1)

    result = _run_sweep(tmp_path, home, bindir)

    assert result.returncode == 0, "the sweep itself must never fail even when a project's verify errors"
    assert _counter_path(home, "proj").read_text().strip() == "1"
    assert "failed/timeout" in result.stdout


def test_sweep_only_touches_configured_projects(tmp_path: Path) -> None:
    """P1-2 regression guard: with many top-level dirs under $HANDOFF_HOME but only ONE in
    ``ledger_shadow_projects``, the sweep must create ``ledger-state/`` in EXACTLY that one
    and leave every other dir (unrelated projects, coordination-chain state dirs, and the
    former ``locks``/``_recovery``/``_gc_quarantine`` reserved names) byte-untouched — no
    ``mkdir``, no spurious counter. Pre-fix the all-dirs scan polluted every one of them."""
    home = tmp_path / "handoff"
    # the ONE opted-in project + a spread of dirs that must stay untouched
    untouched = ["other-proj", "sw-coord-p99", "locks", "_recovery", "_gc_quarantine"]
    (home / "proj" / "ack").mkdir(parents=True)
    for d in untouched:
        (home / d).mkdir(parents=True)
    _write_shadow_config(home, ["proj"])
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": false}')

    result = _run_sweep(tmp_path, home, bindir)

    assert result.returncode == 0, result.stderr
    assert (home / "proj" / "ledger-state" / "verify-sweep-degraded-count").exists()
    for d in untouched:
        assert not (home / d / "ledger-state").exists(), f"{d} must be left untouched"


def test_sweep_no_op_when_no_shadow_projects_configured(tmp_path: Path) -> None:
    """P1-2: with an existing project dir but NO ``ledger_shadow_projects`` (absent config),
    the sweep no-ops — it must NOT fall back to iterating all dirs and creating ledger-state
    for a project that never opted into the shadow ledger."""
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    # deliberately NO config.json written
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')

    result = _run_sweep(tmp_path, home, bindir)

    assert result.returncode == 0
    assert "no-op" in result.stdout
    assert not (home / "proj" / "ledger-state").exists()


def test_sweep_no_op_when_shadow_projects_list_empty(tmp_path: Path) -> None:
    """P1-2: an EMPTY ``ledger_shadow_projects`` list is also a no-op (not a fall-back)."""
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    _write_shadow_config(home, [])
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')

    result = _run_sweep(tmp_path, home, bindir)

    assert result.returncode == 0
    assert "no-op" in result.stdout
    assert not (home / "proj" / "ledger-state").exists()


def test_sweep_no_op_when_handoff_binary_missing(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    empty_bindir = tmp_path / "empty"
    empty_bindir.mkdir()
    env = dict(os.environ)
    env["HANDOFF_HOME"] = str(home)
    env["HANDOFF_BIN"] = "definitely-not-a-real-binary-xyz"
    result = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0
    assert "not on PATH" in result.stdout
    assert not (home / "proj" / "ledger-state").exists()
