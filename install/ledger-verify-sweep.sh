#!/bin/bash
# (1b-2 部署前隐患修 #1: shebang zsh→bash — zsh 每次执行都 source ~/.zshenv，其中无条件
#  `export HANDOFF_HOME` 会覆盖调用方传入的自定义 HANDOFF_HOME → 测试隔离/自定义 home 调用
#  被破坏；bash 非交互非登录 shell 不读任何 rc 文件，无此行为。)
# ledger-verify-sweep.sh — HF-v2 Phase 1b hourly `handoff ledger verify --all` advisory
# sweep (design audits/hf-v2-evolution-design.md v3.3 §3.1: "1b 把 handoff ledger verify
# --all 挂进 hourly wrapper" + "DEGRADED 连续 ≥3 次 → osascript 通知 owner").
#
# Placement note (worker decision, per brief §1.3): kept as a TRACKED source file under
# install/ — like worker-autoclose-sweep-all.sh's ROLE, but that script itself lives only
# as a deployed runtime artifact under ~/.claude-handoff/supervisor-monitor/, never
# committed to this repo. This file stays reviewable/testable in-tree instead. It is NOT
# on the post-commit auto-deploy manifest (that hook only matches the two literal paths
# install/auto-continue.sh / install/dump-handoff.py — see .git/hooks/post-commit) and
# install.sh does not copy it anywhere: the coordinator copies it to
# ~/.claude-handoff/supervisor-monitor/ledger-verify-sweep.sh + wires an hourly launchd
# job (mirroring the worker-autoclose-sweep-all.sh precedent) as a POST-review deploy
# action — this worker does not install any scheduler (§1.3: "不要自己去装 launchd plist
# / 接入真实 hourly 调度").
#
# SAFETY:
#   • Pure read: `handoff ledger verify --all` never gates/blocks/mutates a sidecar — it
#     only replays events.jsonl + scans the filesystem (see ledger.py's own C0 boundary
#     docstring). The only write this SCRIPT itself performs is its own persistent
#     DEGRADED counter file, never a project sidecar.
#   • Gated by ledger_shadow_projects implicitly: a project not opted in just reports an
#     UNVERIFIABLE-heavy (never falsely OK) report — see ledger.py's verify() fail-safe.
#   • BOUNDED: each per-project `handoff ledger verify --all` call is hard-bounded to
#     $LEDGER_SWEEP_TIMEOUT seconds (default 60) — a wedged project never blocks the
#     fleet-wide loop (mirrors worker-autoclose-sweep-all.sh's run_one bound).
#   • Advisory only: a failed/timed-out verify call is treated as a DEGRADED signal for
#     the notification counter (never crashes the sweep, never touched exit code beyond 0).
set -u
export HANDOFF_HOME="${HANDOFF_HOME:-$HOME/.claude-handoff}"
HH="$HANDOFF_HOME"
CONFIG="$HH/config.json"
HANDOFF_BIN="${HANDOFF_BIN:-handoff}"
TMO="${LEDGER_SWEEP_TIMEOUT:-60}"
DEGRADED_THRESHOLD="${LEDGER_SWEEP_DEGRADED_THRESHOLD:-3}"
# 1b-2 fix1 P1-C: sustained-alert re-notify interval — after the first threshold hit,
# re-ring every N further consecutive DEGRADED runs (default 24 ≈ one day at the hourly
# cadence). Pre-fix `-eq` rang exactly ONCE per saturation: under a long-lived DEGRADED
# (e.g. pre-baseline migration noise) the single ring scrolls away and every SUBSEQUENT
# real drift is silent forever. Guarded to a positive integer (0/garbage → default).
RENOTIFY_EVERY="${LEDGER_SWEEP_RENOTIFY_EVERY:-24}"
case "$RENOTIFY_EVERY" in (''|*[!0-9]*|0) RENOTIFY_EVERY=24 ;; esac
# 1b-2 部署前隐患修 #2: osascript 环境探针 — Linux/无 GUI 环境（CI、ssh-only box）没有
# osascript，通知必须降级为 stdout 告警而非静默吞掉（advisory sweep 的唯一出口不能无声消失）。
# env-overridable（镜像 HANDOFF_BIN 惯例）: 测试用一个不存在的名字驱动降级分支，不必抠 PATH。
OSASCRIPT_BIN="${LEDGER_SWEEP_OSASCRIPT:-osascript}"
# 1b-2 fix1 P2-3: pin the config-parse python to the ABSOLUTE system interpreter — a bare
# PATH `python3` can resolve to a wrapper shim (the launcher's :55-66 documents the same
# hazard: the tob-modern-python uv-shim intercepts bare `python3` and exits non-zero),
# which would make _shadow_projects silently print nothing → the whole sweep no-ops
# forever with no signal. Mirrors auto-continue.sh's HANDOFF_PYTHON_CMD pattern:
# absolute /usr/bin/python3 preferred, bare fallback only where it doesn't exist,
# explicit env override always wins (tests / non-mac hosts).
if [ -z "${LEDGER_SWEEP_PYTHON:-}" ]; then
  if [ -x /usr/bin/python3 ]; then LEDGER_SWEEP_PYTHON=/usr/bin/python3; else LEDGER_SWEEP_PYTHON=python3; fi
fi

command -v "$HANDOFF_BIN" >/dev/null 2>&1 || {
  echo "[ledger-sweep] '$HANDOFF_BIN' CLI not on PATH — skip (fail-safe no-op)"
  exit 0
}
[ -d "$HH" ] || { echo "[ledger-sweep] HANDOFF_HOME missing: $HH"; exit 0; }

TIMEOUT_BIN=""
for cand in /opt/homebrew/bin/timeout /opt/homebrew/bin/gtimeout /usr/local/bin/gtimeout /usr/bin/timeout; do
  if [ -x "$cand" ]; then
    TIMEOUT_BIN="$cand"
    break
  fi
done

# _run_verify <proj> — print `handoff ledger verify --project <proj> --all` JSON to
# stdout, hard-bounded to $TMO seconds. Mirrors worker-autoclose-sweep-all.sh's run_one
# dual-path (external `timeout` binary when present, self-contained background-pid +
# watchdog fallback otherwise — macOS ships neither `timeout` nor `gtimeout` by default).
_run_verify() {
  local proj="$1"
  if [ -n "$TIMEOUT_BIN" ]; then
    "$TIMEOUT_BIN" -k 3 "$TMO" "$HANDOFF_BIN" ledger verify --project "$proj" --all 2>&1
    return $?
  fi
  "$HANDOFF_BIN" ledger verify --project "$proj" --all 2>&1 &
  local pid=$!
  ( sleep "$TMO"; kill -TERM "$pid" 2>/dev/null; sleep 3; kill -KILL "$pid" 2>/dev/null ) &
  local watch_pid=$!
  wait "$pid" 2>/dev/null
  local rc=$?
  kill -TERM "$watch_pid" 2>/dev/null
  wait "$watch_pid" 2>/dev/null
  return $rc
}

_counter_path() {
  echo "$HH/$1/ledger-state/verify-sweep-degraded-count"
}

# _bump_and_maybe_notify <proj> <1|0> — a PERSISTENT (survives across sweep invocations)
# consecutive-DEGRADED counter per project. Resets to 0 on a clean run. Sustained-alert
# semantics (1b-2 fix1 P1-C): first ring the moment the count reaches
# $DEGRADED_THRESHOLD, then one repeat ring every $RENOTIFY_EVERY further consecutive
# DEGRADED runs (not every hour — bounded spam), until a clean run resets the counter.
_bump_and_maybe_notify() {
  local proj="$1" degraded="$2"
  local cpath
  cpath="$(_counter_path "$proj")"
  mkdir -p "$(dirname "$cpath")"
  local n=0
  if [ -f "$cpath" ]; then
    n="$(cat "$cpath" 2>/dev/null)"
    case "$n" in (''|*[!0-9]*) n=0 ;; esac
  fi
  if [ "$degraded" = "1" ]; then
    n=$((n + 1))
  else
    n=0
  fi
  echo "$n" > "$cpath"
  if [ "$n" -ge "$DEGRADED_THRESHOLD" ] && [ $(( (n - DEGRADED_THRESHOLD) % RENOTIFY_EVERY )) -eq 0 ]; then
    # 1b-2 隐患修 #2: 无 osascript（Linux/无 GUI）→ stdout 告警，不静默（advisory sweep 的
    # 通知出口不能无声消失）；有 → 原通知路径不变。
    if command -v "$OSASCRIPT_BIN" >/dev/null 2>&1; then
      "$OSASCRIPT_BIN" -e "display notification \"$proj: handoff ledger verify --all DEGRADED ${n} 次连续\" with title \"HF-v2 ledger sweep\" subtitle \"$proj\" sound name \"Basso\"" >/dev/null 2>&1
    else
      echo "[ledger-sweep] notify: $proj DEGRADED x$n (no $OSASCRIPT_BIN — stdout fallback, non-GUI env)"
    fi
  fi
}

# _shadow_projects — print the config's ``ledger_shadow_projects`` list (one slug per line).
# The sweep's scope is EXACTLY the projects opted into the shadow ledger — NOT every top-level
# dir under $HANDOFF_HOME. The fleet home holds 50+ unrelated project / coordination-chain
# state dirs; iterating all of them made this advisory sweep ``mkdir -p <dir>/ledger-state``
# (+ risk a spurious DEGRADED notification) inside EVERY one — cross-fleet filesystem pollution
# for projects that never opted in (brief §1.2 P1-2). Fail-SAFE to EMPTY on ANY problem (missing
# file / bad JSON / missing key / non-list / no python3): an empty list ⇒ the sweep no-ops
# entirely (iterates nothing) — never a fall-back to the all-dirs scan we are removing.
_shadow_projects() {
  [ -f "$CONFIG" ] || return 0
  "$LEDGER_SWEEP_PYTHON" - "$CONFIG" 2>/dev/null <<'PY'
import json, sys
try:
    projs = json.load(open(sys.argv[1])).get("ledger_shadow_projects", [])
    if isinstance(projs, list):
        for p in projs:
            if isinstance(p, str) and p:
                print(p)
except Exception:
    pass
PY
}

echo "[ledger-sweep $(date '+%F %T')] begin"
projects="$(_shadow_projects)"
if [ -z "$projects" ]; then
  echo "[ledger-sweep] no ledger_shadow_projects in $CONFIG — no-op (nothing opted into the shadow ledger)"
  echo "[ledger-sweep $(date '+%F %T')] done"
  exit 0
fi
printf '%s\n' "$projects" | while IFS= read -r proj; do
  [ -n "$proj" ] || continue
  out="$(_run_verify "$proj")"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "[ledger-sweep] $proj: verify --all failed/timeout (rc=$rc) — counted as DEGRADED signal"
    _bump_and_maybe_notify "$proj" 1
    continue
  fi
  if echo "$out" | grep -q '"any_degraded": *true'; then
    echo "[ledger-sweep] $proj: any_degraded=true"
    _bump_and_maybe_notify "$proj" 1
  else
    _bump_and_maybe_notify "$proj" 0
  fi
done
echo "[ledger-sweep $(date '+%F %T')] done"
