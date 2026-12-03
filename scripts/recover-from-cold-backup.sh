#!/usr/bin/env bash
# recover-from-cold-backup.sh - turn a cold node backup into restorable dumps.
#
#   sudo bash scripts/recover-from-cold-backup.sh backups/cold-<timestamp>
#
# Extracts copies of every MongoDB data directory and CDR database in the backup,
# opens each MongoDB copy in a throwaway container without network, and writes
# <backup>/recovered-*/mongo-N/ for `backup-lab.sh restore-mongo`. The backup
# archives and the kind node are never changed, and nothing is restored.
set -euo pipefail
umask 077
die() { echo "[recover] ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
[ -f "${1:-}/SHA256SUMS" ] || die "usage: $0 backups/cold-<timestamp> (a finished backup with SHA256SUMS)"
B="$(cd "$1" && pwd)"
(cd "$B" && sha256sum --quiet -c SHA256SUMS) || die "backup checksums do not match"
OUT="$(mktemp -d "$B/recovered-XXXXXX")"
IMAGE=docker.io/library/mongo:8.0

n=0; c=0
for archive in "$B"/volume-*.tar.gz "$B"/writable-layer.tar.gz; do
  list="$(tar -tzf "$archive")"
  while IFS= read -r wt; do
    [ -n "$wt" ] || continue
    n=$((n+1)); src="$(dirname "$wt")"; work="$OUT/mongo-$n/data"
    mkdir -p "$work"
    tar -xzf "$archive" -C "$work" --no-same-owner --exclude='*/mongod.lock' \
      --strip-components="$(tr -cd / <<<"$src/" | wc -c)" "$src"
    echo "[recover] mongo-$n: $(basename "$archive") $src"
    echo "          last written: $(date -r "$work/WiredTiger.wt" '+%F %T')"
    name="allo-recover-$$-$n"
    podman run -d --rm --network none --user 0 --name "$name" -v "$work:/data/db:Z" "$IMAGE" mongod --dbpath /data/db >/dev/null
    for _ in $(seq 60); do podman exec "$name" mongosh --quiet --eval 1 >/dev/null 2>&1 && break; sleep 1; done
    if count="$(podman exec "$name" mongosh --quiet open5gs --eval 'db.subscribers.countDocuments()' 2>/dev/null)"; then
      podman exec "$name" mongodump --quiet --db open5gs --archive --gzip > "$OUT/mongo-$n/open5gs.archive.gz"
      (cd "$OUT/mongo-$n" && sha256sum open5gs.archive.gz > SHA256SUMS)
      echo "          subscribers: $count"
    else
      echo "          could NOT be opened; the raw copy is in $work"
    fi
    podman stop -t 10 "$name" >/dev/null 2>&1 || true
  done < <(grep -E '/WiredTiger\.wt$' <<<"$list" || true)
  while IFS= read -r db; do
    [ -n "$db" ] || continue
    c=$((c+1)); mkdir -p "$OUT/cdr-$c/raw"
    tar -xzf "$archive" -C "$OUT/cdr-$c/raw" --no-same-owner --wildcards --strip-components="$(tr -cd / <<<"$db" | wc -c)" "$db*"
    sqlite3 "$OUT/cdr-$c/raw/kamailio.sqlite" ".backup '$OUT/cdr-$c/kamailio.sqlite'"
    (cd "$OUT/cdr-$c" && sha256sum kamailio.sqlite > SHA256SUMS)
    echo "[recover] cdr-$c: $(sqlite3 "$OUT/cdr-$c/kamailio.sqlite" 'select count(*)||" CDRs, last ended "||coalesce(max(end_time),"-") from cdrs')"
  done < <(grep -E '/kamailio\.sqlite$' <<<"$list" || true)
done
[ "$n" -gt 0 ] || die "no MongoDB data found in the backup"
if [ -n "${SUDO_UID:-}" ]; then
  chown "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" "$OUT"
  for d in "$OUT"/mongo-* "$OUT"/cdr-*; do
    [ -d "$d" ] || continue
    chown "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" "$d" "$d"/SHA256SUMS "$d"/*.gz "$d"/*.sqlite 2>/dev/null || true
  done
fi
echo "[recover] DONE: $OUT"
echo "Pick the mongo-N with your expected subscriber count and the latest write time."
