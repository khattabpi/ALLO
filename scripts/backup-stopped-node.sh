#!/usr/bin/env bash
# backup-stopped-node.sh - cold backup of the STOPPED kind node container.
#
#   sudo bash scripts/backup-stopped-node.sh           inspect, back up and verify
#   sudo bash scripts/backup-stopped-node.sh inspect   only show what would be saved
#
# It only reads the container: nothing is started, stopped, removed or changed.
# Saves every mounted volume plus the writable layer (MongoDB, CDRs, etcd, images).
# Output: backups/cold-<timestamp>/, root-only, git-ignored. It contains subscriber
# keys and cluster admin credentials: do not share it.
set -euo pipefail
umask 077
C="${NODE_CONTAINER:-open5gs-cluster-control-plane}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die() { echo "[cold-backup] ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
field() { podman inspect "$C" --format "$1"; }
assert_stopped() { [ "$(field '{{.State.Status}}')" = exited ] || die "container $C is not stopped"; }

assert_stopped
UPPER="$(field '{{.GraphDriver.Data.UpperDir}}')"
[ -d "$UPPER" ] || die "writable layer not found: '$UPPER'"
mapfile -t VOLUMES < <(field '{{range .Mounts}}{{if eq .Type "volume"}}{{.Source}}{{"\n"}}{{end}}{{end}}' | sed '/^$/d')
[ "${#VOLUMES[@]}" -gt 0 ] || die "no volumes found"

echo "Container: $C  exit=$(field '{{.State.ExitCode}}')  restart-policy=$(field '{{.HostConfig.RestartPolicy.Name}}')"
field '{{range .Mounts}}  {{.Type}} {{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'
echo "Bind mounts are host files and are not archived."
du -sh "$UPPER" "${VOLUMES[@]}"
echo "Databases found:"
FOUND="$(find "$UPPER" "${VOLUMES[@]}" \( -name WiredTiger.wt -o -name kamailio.sqlite -o -path '*/etcd/member/snap/db' \) -printf '  %TY-%Tm-%Td %TH:%TM %10s %p\n')"
echo "${FOUND:-  none}"
[ "${1:-}" = inspect ] && exit 0
grep -q WiredTiger.wt <<<"$FOUND" || die "no MongoDB files found; nothing was written. Review the output above"

need=$(du -sck "$UPPER" "${VOLUMES[@]}" | awk 'END{print $1}')
free=$(df -Pk "$REPO_ROOT" | awk 'NR==2{print $4}')
[ "$free" -gt "$need" ] || die "not enough free space (${free}K free, up to ${need}K needed)"

B="$REPO_ROOT/backups/cold-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$REPO_ROOT/backups"; mkdir "$B"
podman inspect "$C" > "$B/container-inspect.json"
podman network inspect kind > "$B/network-inspect.json" 2>/dev/null || true
T=(--numeric-owner --acls --selinux --xattrs '--xattrs-include=*' --sparse)
save() { # source-dir name
  echo "[cold-backup] archiving $2"
  tar "${T[@]}" -C "$1" -czf "$B/$2.tar.gz" .
  gzip -t "$B/$2.tar.gz"
  tar --numeric-owner -C "$1" -dzf "$B/$2.tar.gz" || die "$2 does not match its source"
  echo "[cold-backup] $2 matches its source"
}
save "$UPPER" writable-layer
i=0; for v in "${VOLUMES[@]}"; do save "$v" "volume-$i"; echo "volume-$i $v" >> "$B/VOLUMES.txt"; i=$((i+1)); done
assert_stopped
(cd "$B" && sha256sum -- *.json *.txt *.tar.gz > SHA256SUMS && sha256sum --quiet -c SHA256SUMS)

# CDR check on an extracted copy, never on the original
mkdir "$B/check"
for a in "$B"/*.tar.gz; do
  tar -xzf "$a" -C "$B/check" --no-same-owner --wildcards '*/kamailio.sqlite*' 2>/dev/null || true
done
find "$B/check" -name kamailio.sqlite -print0 | while IFS= read -r -d '' f; do
  echo "[cold-backup] CDR copy: integrity=$(sqlite3 "$f" 'pragma integrity_check') cdrs=$(sqlite3 "$f" 'select count(*) from cdrs')"
done
echo "[cold-backup] DONE: $B"
echo "MongoDB files are copied but have not been opened; that needs a restore test on a copy."
