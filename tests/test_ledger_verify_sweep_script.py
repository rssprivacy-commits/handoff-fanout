"""install/ledger-verify-sweep.sh — HF-v2 Phase 1b hourly ``handoff ledger verify --all``
advisory sweep. Manual-invocation integration tests (DoD §1.3: "你只交付脚本本身 +
单元/集成测试证明它在被手动调用时行为正确") — a fake ``handoff``/``osascript`` on PATH
lets the script's counter/notification logic be driven deterministically without a real
ledger or a real notification popping up on the machine running the suite.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "install" / "ledger-verify-sweep.sh"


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


def test_sweep_notifies_after_three_consecutive_degraded_runs(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": true}')
    osa_log = tmp_path / "osascript.log"

    for i in range(1, 4):
        result = _run_sweep(tmp_path, home, bindir)
        assert result.returncode == 0, result.stderr
        assert _counter_path(home, "proj").read_text().strip() == str(i)

    assert osa_log.exists(), "expected exactly one notification after the 3rd consecutive DEGRADED"
    assert osa_log.read_text().count("CALLED:") == 1

    # a 4th consecutive DEGRADED run must NOT repeat-notify (no notification spam)
    _run_sweep(tmp_path, home, bindir)
    assert _counter_path(home, "proj").read_text().strip() == "4"
    assert osa_log.read_text().count("CALLED:") == 1


def test_sweep_resets_counter_on_clean_run(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "proj" / "ack").mkdir(parents=True)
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
    bindir = _fake_bin_dir(tmp_path, handoff_output="", handoff_rc=1)

    result = _run_sweep(tmp_path, home, bindir)

    assert result.returncode == 0, "the sweep itself must never fail even when a project's verify errors"
    assert _counter_path(home, "proj").read_text().strip() == "1"
    assert "failed/timeout" in result.stdout


def test_sweep_skips_reserved_directory_names(tmp_path: Path) -> None:
    home = tmp_path / "handoff"
    (home / "locks").mkdir(parents=True)
    (home / "_recovery").mkdir(parents=True)
    (home / "proj" / "ack").mkdir(parents=True)
    bindir = _fake_bin_dir(tmp_path, handoff_output='{"any_degraded": false}')

    result = _run_sweep(tmp_path, home, bindir)

    assert result.returncode == 0
    assert not (home / "locks" / "ledger-state").exists()
    assert not (home / "_recovery" / "ledger-state").exists()
    assert (home / "proj" / "ledger-state" / "verify-sweep-degraded-count").exists()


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
