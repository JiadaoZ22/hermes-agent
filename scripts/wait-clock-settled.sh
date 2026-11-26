#!/bin/sh
# wait-clock-settled.sh — block until the wall clock is trustworthy, then return 0.
#
# Why this exists
# ---------------
# On a dual-boot box the hardware RTC can hold a skewed wall time (the classic
# Windows local-time vs Linux UTC conflict: an exact timezone-sized offset). At
# boot the kernel seeds the system clock from that RTC *before* systemd-timesyncd
# corrects it. A long-lived service started in that window computes
# threading.Event / condition absolute deadlines against the wrong epoch; when NTP
# then steps the clock BACKWARD, those waits park for the full offset (observed:
# ~8h), silently freezing the in-process cron ticker and housekeeping threads
# while the asyncio/gateway core keeps serving.
#
# Call this as a standalone command at the very top of a gateway launch wrapper:
#     sh /path/to/wait-clock-settled.sh || true
#     exec <real gateway command>
# It ALWAYS exits 0 — a clock guard must delay, never prevent, service start.
# Execution-only by design (do not source it): sourcing an `exit` script would
# terminate the parent shell.
#
# Pure POSIX sh. Bounded wait; degrades gracefully when timedatectl/DBus is
# absent or NTP is disabled.
#
# Environment overrides
#   HERMES_CLOCK_WAIT_MAX      total seconds to wait for sync     (default 120)
#   HERMES_CLOCK_POLL_INTERVAL seconds between timedatectl polls   (default 5)
#   HERMES_CLOCK_SKIP=1        bypass the guard entirely
#   HERMES_CLOCK_UNSETTLED_MARKER  file to touch if budget expires unsynced

if [ "${HERMES_CLOCK_SKIP:-0}" = "1" ]; then
  exit 0
fi

_wait_max=${HERMES_CLOCK_WAIT_MAX:-120}
_poll=${HERMES_CLOCK_POLL_INTERVAL:-5}

# Sanity-clamp numerics; fall back to defaults on anything non-numeric.
case "$_wait_max" in (*[!0-9]*|"") _wait_max=120;; esac
case "$_poll" in (*[!0-9]*|"") _poll=5;; esac
[ "$_poll" -lt 1 ] 2>/dev/null && _poll=5
[ "$_wait_max" -lt 0 ] 2>/dev/null && _wait_max=120

# No timedatectl (minimal container / non-systemd host): nothing to wait on.
if ! command -v timedatectl >/dev/null 2>&1; then
  exit 0
fi

# NTP disabled entirely? No sync event is coming — don't wait.
_ntp=$(timedatectl show -p NTP --value 2>/dev/null)
if [ "$_ntp" = "no" ]; then
  exit 0
fi

_waited=0
while [ "$_waited" -lt "$_wait_max" ]; do
  _sync=$(timedatectl show -p NTPSynchronized --value 2>/dev/null)
  if [ "$_sync" = "yes" ]; then
    exit 0   # clock corrected (or was right from the start)
  fi
  sleep "$_poll"
  _waited=$((_waited + _poll))
done

# Budget exhausted without a confirmed sync. Record it (if requested) but do NOT
# fail — the service still starts, accepting the boot-time clock risk.
if [ -n "${HERMES_CLOCK_UNSETTLED_MARKER:-}" ]; then
  touch "$HERMES_CLOCK_UNSETTLED_MARKER" 2>/dev/null || true
fi
exit 0
