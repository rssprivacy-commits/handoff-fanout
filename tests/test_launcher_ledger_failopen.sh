#!/usr/bin/env bash
# HF-v2 1b-2 — launcher shadow-ledger FAIL-OPEN negative assertions (brief §3 "最重要").
#
# Contract under test (install/auto-continue.sh ledger_append / write_ack):
#   A missing / hung / refusing handoff CLI must leave the launcher's PRIMARY writes
#   byte-identical: the ack file is still written, the function still returns 0, and a
#   hung CLI is hard-bounded by HANDOFF_LEDGER_TIMEOUT (never wedges a spawn strand).
#   Conversely, on the happy path the CLI must be invoked with the exact 1b-2 argv
#   contract (--kind ack.<state> --source bash-launcher --writer auto-continue.sh ...).
#
# Strategy (mirrors tests/test_winlist_failsafe.sh): extract the REAL bash functions
# from auto-continue.sh by name (awk on `^name() {` ... first `^}` at column 0) and
# source them, so the assertions run against the live launcher code — never a
# re-implementation. Exit 0 on full pass, non-zero on any failure.
# Run: bash tests/test_launcher_ledger_failopen.sh   (also wrapped by
# tests/test_launcher_ledger_events.py::test_bash_failopen_suite for the pytest run).

set -u

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER="$SELF_DIR/../install/auto-continue.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

fail=0
pass() { printf 'PASS: %s\n' "$1"; }
fyi()  { printf 'FAIL: %s\n' "$1"; fail=1; }

extract_fn() {
    awk -v fn="$1" '
        $0 ~ "^" fn "\\(\\) \\{" { inblk=1 }
        inblk { print }
        inblk && /^\}$/ { exit }
    ' "$LAUNCHER"
}

FNS="$WORK/funcs.sh"
{
    extract_fn _ledger_hash16
    echo
    extract_fn ledger_append
    echo
    extract_fn write_ack
    echo
    extract_fn run_with_timeout
} > "$FNS"

for f in _ledger_hash16 ledger_append write_ack run_with_timeout; do
    grep -q "^$f() {" "$FNS" || { echo "ERROR: could not extract $f from launcher"; exit 2; }
done

# env the extracted functions read (the launcher normally sets these at the top)
HANDOFF_ROOT="$WORK/home"
LOG="$WORK/launcher.log"
HANDOFF_SHA256_CMD=/usr/bin/shasum
HANDOFF_TIMEOUT_CMD=""              # force the run_with_timeout (bg+poll+kill) path
HANDOFF_LEDGER_TIMEOUT=1
export HANDOFF_ROOT LOG HANDOFF_SHA256_CMD HANDOFF_TIMEOUT_CMD HANDOFF_LEDGER_TIMEOUT
mkdir -p "$HANDOFF_ROOT/demo"

# shellcheck disable=SC1090
. "$FNS"

# ── case 1: CLI binary missing → ack still written, rc 0 (fail-open) ────────────
HANDOFF_LEDGER_BIN="$WORK/definitely/nonexistent/handoff"
write_ack "$HANDOFF_ROOT/demo" t1 spawned "detail-1"; rc=$?
if [ "$rc" = "0" ] && grep -q "detail-1" "$HANDOFF_ROOT/demo/ack/t1.spawned"; then
    pass "missing CLI binary: ack written + rc=0 (fail-open)"
else
    fyi "missing CLI binary: rc=$rc ack=$(cat "$HANDOFF_ROOT/demo/ack/t1.spawned" 2>/dev/null || echo MISSING)"
fi

# ── case 2: CLI hangs → bounded by HANDOFF_LEDGER_TIMEOUT, ack still written ────
HANG="$WORK/hang-handoff"
printf '#!/bin/bash\nsleep 300\n' > "$HANG"; chmod +x "$HANG"
HANDOFF_LEDGER_BIN="$HANG"
t0=$(/bin/date +%s)
write_ack "$HANDOFF_ROOT/demo" t2 submitted "detail-2"; rc=$?
t1=$(( $(/bin/date +%s) - t0 ))
if [ "$rc" = "0" ] && [ -f "$HANDOFF_ROOT/demo/ack/t2.submitted" ] && [ "$t1" -lt 15 ]; then
    pass "hung CLI: bounded (${t1}s < 15s) + ack written + rc=0"
else
    fyi "hung CLI: rc=$rc elapsed=${t1}s ack_exists=$([ -f "$HANDOFF_ROOT/demo/ack/t2.submitted" ] && echo y || echo n)"
fi

# ── case 3: CLI refuses (exit 1 + stderr, the not-opted-in project shape) ───────
REFUSE="$WORK/refuse-handoff"
printf '#!/bin/bash\necho "refused: not in ledger_shadow_projects" >&2\nexit 1\n' > "$REFUSE"; chmod +x "$REFUSE"
HANDOFF_LEDGER_BIN="$REFUSE"
write_ack "$HANDOFF_ROOT/demo" t3 spawned "detail-3"; rc=$?
if [ "$rc" = "0" ] && [ -f "$HANDOFF_ROOT/demo/ack/t3.spawned" ]; then
    pass "refusing CLI (gate off): ack written + rc=0 (the free launcher-side switch)"
else
    fyi "refusing CLI: rc=$rc"
fi

# ── case 4: happy path argv contract (recording stub) ───────────────────────────
SINK="$WORK/argv.log"
REC="$WORK/rec-handoff"
printf '#!/bin/bash\nprintf "%%s\\n" "$*" >> "%s"\nexit 0\n' "$SINK" > "$REC"; chmod +x "$REC"
HANDOFF_LEDGER_BIN="$REC"
write_ack "$HANDOFF_ROOT/demo" t4 spawned "detail-4"
line=$(tail -1 "$SINK" 2>/dev/null || echo "")
ok=1
for want in "ledger append" "--project demo" "--task t4" "--kind ack.spawned" "--op create" \
            "--relpath demo/ack/t4.spawned" "--source bash-launcher" "--writer auto-continue.sh"; do
    case "$line" in *"$want"*) : ;; *) ok=0; echo "  missing argv fragment: $want" ;; esac
done
case "$line" in *--content-hash\ ????????????????*) : ;; *) ok=0; echo "  missing 16-char --content-hash" ;; esac
if [ "$ok" = "1" ]; then pass "argv contract (spawned → ack.spawned create, full identity flags)"; else fyi "argv contract: $line"; fi

# ── case 5: 覆写 (pre-existing ack) → op update ─────────────────────────────────
write_ack "$HANDOFF_ROOT/demo" t4 spawned "detail-4-again"
line=$(tail -1 "$SINK")
case "$line" in
    *"--op update"*) pass "pre-existing ack 覆写 → --op update" ;;
    *) fyi "覆写 op: $line" ;;
esac

# ── case 6: state=failed is NOT a census kind → no CLI call at all ──────────────
n_before=$(grep -c . "$SINK")
write_ack "$HANDOFF_ROOT/demo" t5 failed "boom"
n_after=$(grep -c . "$SINK")
if [ "$n_before" = "$n_after" ] && [ -f "$HANDOFF_ROOT/demo/ack/t5.failed" ]; then
    pass "state=failed: ack written, NO ledger event (非 kind, census precedent)"
else
    fyi "state=failed: sink grew $n_before → $n_after"
fi

# ── case 7: content-hash mirrors ledger.content_hash16 (sha256[:16]) ────────────
echo -n "known-bytes" > "$WORK/hashme"
got=$(_ledger_hash16 "$WORK/hashme")
want=$(/usr/bin/shasum -a 256 "$WORK/hashme" | /usr/bin/cut -c1-16)
if [ -n "$got" ] && [ "$got" = "$want" ]; then
    pass "_ledger_hash16 == sha256 hexdigest[:16]"
else
    fyi "_ledger_hash16: got=$got want=$want"
fi

exit "$fail"
