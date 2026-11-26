#!/bin/sh
# test_wait_clock_guard.sh — regression tests for scripts/wait-clock-settled.sh
#
# Covers the bug fixed on 2026-11-26: an earlier version tried to detect
# sourced-vs-executed mode with a `basename "$0"` check that misclassified when
# the parent's `$0` ended in the same suffix, and its SKIP-branch output was
# swallowed. The guard is now execution-only POSIX sh with no `$0`/basename
# logic at all. These tests pin that contract under both /bin/sh (dash) and bash.
#
# Run: sh tests/scripts/test_wait_clock_guard.sh
# Exit: 0 all pass, non-zero on first failure.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
GUARD="$REPO/scripts/wait-clock-settled.sh"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
FAIL=0

ok()   { printf 'ok   - %s\n' "$1"; }
no()   { printf 'FAIL - %s\n' "$1" >&2; FAIL=1; }
check(){ if [ "$1" = "$2" ]; then ok "$3"; else no "$3 (want [$1] got [$2])"; fi; }

# Stub timedatectl whose behavior is selected by the STUB env var.
mkdir -p "$TMP/bin"
cat > "$TMP/bin/timedatectl" <<'STUB'
#!/bin/sh
# $3 holds the property name for `timedatectl show -p NAME --value`
case "$3" in
  NTP)             echo "${STUB_NTP:-yes}" ;;
  NTPSynchronized) echo "${STUB_SYNC:-yes}" ;;
esac
STUB
chmod +x "$TMP/bin/timedatectl"

for SH in /bin/sh /usr/bin/bash; do
  [ -x "$SH" ] || { echo "skip $SH (absent)"; continue; }
  PFX="[$(basename "$SH")]"

  # 1. SKIP bypass returns 0 and prints nothing (the swallowed-output case).
  out=$(HERMES_CLOCK_SKIP=1 "$SH" "$GUARD" 2>&1); rc=$?
  check 0 "$rc" "$PFX SKIP returns 0"
  check "" "$out" "$PFX SKIP is silent"

  # 2. No timedatectl on PATH -> immediate success (minimal container).
  mkdir -p "$TMP/empty"
  out=$(env -i PATH="$TMP/empty" HOME="$HOME" "$SH" "$GUARD" 2>&1); rc=$?
  check 0 "$rc" "$PFX missing timedatectl -> 0"

  # 3. NTP disabled -> immediate success (no sync event is coming).
  out=$(PATH="$TMP/bin:/usr/bin" STUB_NTP=no "$SH" "$GUARD" 2>&1); rc=$?
  check 0 "$rc" "$PFX NTP=no -> 0"

  # 4. Already synchronized -> immediate success.
  out=$(PATH="$TMP/bin:/usr/bin" STUB_NTP=yes STUB_SYNC=yes "$SH" "$GUARD" 2>&1); rc=$?
  check 0 "$rc" "$PFX NTPSynchronized=yes -> 0"

  # 5. Never syncs within a small numeric budget -> still 0, marker touched, bounded.
  MARK="$TMP/marker.$(basename "$SH")"
  start=$(date +%s)
  PATH="$TMP/bin:/usr/bin" STUB_NTP=yes STUB_SYNC=no \
    HERMES_CLOCK_WAIT_MAX=3 HERMES_CLOCK_POLL_INTERVAL=1 \
    HERMES_CLOCK_UNSETTLED_MARKER="$MARK" "$SH" "$GUARD"; rc=$?
  elapsed=$(( $(date +%s) - start ))
  check 0 "$rc" "$PFX budget exhausted -> still 0 (never blocks boot)"
  [ -f "$MARK" ] && ok "$PFX unsettled marker written" || no "$PFX unsettled marker missing"
  [ "$elapsed" -lt 8 ] && ok "$PFX wait bounded (~${elapsed}s)" || no "$PFX wait unbounded (${elapsed}s)"

  # 6. Non-numeric budget clamps to default without a crash (no 'integer expected').
  err=$(PATH="$TMP/bin:/usr/bin" STUB_NTP=no HERMES_CLOCK_WAIT_MAX=garbage \
        "$SH" "$GUARD" 2>&1); rc=$?
  check 0 "$rc" "$PFX non-numeric budget clamps, rc 0"
  case "$err" in *"Illegal number"*|*"integer expression"*) no "$PFX numeric clamp noisy";; *) ok "$PFX numeric clamp silent";; esac

  # 7. The contract that fixes the sourced-mode bug: the guard contains no
  #    $0 / BASH_SOURCE / basename self-detection at all.
  if grep -qE 'BASH_SOURCE|basename[[:space:]]+"?\$0|\$\{0#' "$GUARD"; then
    no "$PFX guard reintroduced \$0/basename sourced detection"
  else
    ok "$PFX no \$0/basename sourced-detection logic"
  fi

  # 8. Sourcing terminates the caller (documented execution-only contract):
  #    the AFTER marker must NOT appear, and executing as a subprocess must survive.
  sourced=$("$SH" -c '. "'"$GUARD"'"; echo AFTER_SOURCED' 2>&1)
  case "$sourced" in *AFTER_SOURCED*) no "$PFX sourcing no longer terminates parent (contract drift)";; *) ok "$PFX sourcing terminates parent (execution-only)";; esac
  execd=$("$SH" -c '"'"$SH"'" "'"$GUARD"'"; echo AFTER_EXEC' 2>&1)
  case "$execd" in *AFTER_EXEC*) ok "$PFX subprocess execution survives";; *) no "$PFX subprocess execution did not survive";; esac
done

echo
if [ "$FAIL" -eq 0 ]; then echo "ALL CLOCK-GUARD TESTS PASSED"; else echo "CLOCK-GUARD TESTS FAILED"; fi
exit "$FAIL"
