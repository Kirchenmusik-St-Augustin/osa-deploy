#!/bin/sh
# Fails when Caddy stalls for want of memory, so that OnFailure= of
# caddy-memory-check.service mails an alarm (job-alarm@.service).
#
# The kernel charges the page cache of every file Caddy reads or writes to its
# container limit. When the limit is too small, the kernel keeps evicting
# Caddy's own code and the files it serves, and Caddy stalls for minutes at a
# time without being killed: the container stays healthy while every domain
# behind it times out. Only the pressure stall information of its cgroup shows
# this; memory.events and podman stats do not (the limit is hit all the time
# once the page cache has filled it, which costs nothing as long as the
# working set fits).
#
# Arguments: the cgroup directory of caddy.service, and the share of the last
# five minutes, in percent, during which all of Caddy's tasks may have waited
# for memory before this check fails. Prints nothing while Caddy is fine.
set -eu

cgroup="${1:?usage: caddy-memory-check.sh CGROUP_DIR THRESHOLD_PERCENT}"
threshold="${2:?usage: caddy-memory-check.sh CGROUP_DIR THRESHOLD_PERCENT}"
pressure="${cgroup}/memory.pressure"

# A stopped or restarting Caddy is no memory problem; Restart= and the
# healthcheck of the Quadlet deal with it.
if [ ! -r "$pressure" ]; then
	echo "caddy-memory-check: ${pressure} is missing, Caddy is not running"
	exit 0
fi

# "full avg10=0.00 avg60=1.50 avg300=7.08 total=..." in percent: "full" counts
# only the time in which none of Caddy's tasks could run, so visitors waited.
stalled=$(awk '$1 == "full" { for (i = 2; i <= NF; i++) if ($i ~ /^avg300=/) print substr($i, 8) }' "$pressure")
[ -n "$stalled" ] || {
	echo "caddy-memory-check: no full avg300 value in ${pressure}" >&2
	exit 1
}

awk -v stalled="$stalled" -v threshold="$threshold" 'BEGIN { exit !(stalled + 0 >= threshold + 0) }' || exit 0

printf 'caddy-memory-check: Caddy stalled for want of memory %s%% of the last five minutes (alarm from %s%%), using %s of %s bytes; raise PodmanArgs=--memory in quadlets/caddy/caddy.container\n' \
	"$stalled" "$threshold" "$(cat "${cgroup}/memory.current")" "$(cat "${cgroup}/memory.max")" >&2
exit 1
