#!/usr/bin/env bash
# backup-lab.sh - back up and recover lab data.
#
#   backup-lab.sh backup [DIR]             MongoDB (open5gs), S-CSCF CDR database and
#                                          the Python charging database (read-only)
#   backup-lab.sh verify DIR               checksums and SQLite integrity
#   backup-lab.sh restore-mongo DIR --yes  insert subscribers missing from MongoDB;
#                                          existing documents are never changed
#   backup-lab.sh restore-cdrs DIR --yes   copy CDRs back; only into an empty CDR table,
#                                          keeping row ids so no call is rated twice
#
# Backups contain subscriber keys: they are created mode 0700 under backups/
# (git-ignored).
set -euo pipefail
umask 077
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=mongo-lib.sh
source "${REPO_ROOT}/scripts/mongo-lib.sh"
CMD="${1:-}"; DIR="${2:-}"
die() { echo "[backup-lab] ERROR: $*" >&2; exit 1; }

sqlite_copy='import sqlite3,sys,os,tempfile
src=sqlite3.connect("file:%s?mode=ro"%sys.argv[1],uri=True); t=tempfile.mktemp()
dst=sqlite3.connect(t); src.backup(dst); dst.close()
sys.stdout.buffer.write(open(t,"rb").read()); os.unlink(t)'

verify() {
  (cd "$1" && sha256sum --quiet -c SHA256SUMS) || die "checksum mismatch in $1"
  local f
  for f in "$1"/*.sqlite; do
    [ -e "$f" ] || continue
    [ "$(python3 -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("pragma integrity_check").fetchone()[0])' "$f")" = ok ] || die "corrupt database: $f"
  done
  echo "[backup-lab] verified: $1"
}

case "$CMD" in
  backup)
    DIR="${DIR:-${REPO_ROOT}/backups/$(date +%Y%m%d-%H%M%S)}"
    [ -e "$DIR" ] && die "$DIR already exists"
    mkdir -p "$DIR"
    mongo_tool mongodump --quiet --db open5gs --archive --gzip > "$DIR/open5gs.archive.gz" || die "MongoDB backup failed"
    kubectl -n ims exec deploy/kamailio-scscf -c scscf -- python3 -c "$sqlite_copy" /etc/kamailio/db/kamailio.sqlite > "$DIR/kamailio.sqlite" || die "CDR backup failed"
    charging="${CHARGING_DB_PATH:-${REPO_ROOT}/data/charging.sqlite}"
    if [ -f "$charging" ]; then python3 -c "$sqlite_copy" "$charging" > "$DIR/charging.sqlite"; fi
    ledger="${CHARGING_LEDGER_FILE:-${REPO_ROOT}/data/charging-erlang.ledger}"
    if [ -f "$ledger" ]; then cp "$ledger" "$DIR/charging-erlang.ledger"; fi
    [ -s "$DIR/open5gs.archive.gz" ] && [ -s "$DIR/kamailio.sqlite" ] || die "empty backup file"
    (cd "$DIR" && find . -type f ! -name SHA256SUMS -exec sha256sum {} + > SHA256SUMS)
    verify "$DIR"
    ;;
  verify)
    [ -d "$DIR" ] || die "usage: $0 verify DIR"
    verify "$DIR"
    ;;
  restore-mongo)
    [ -d "$DIR" ] && [ "${3:-}" = "--yes" ] || die "usage: $0 restore-mongo DIR --yes"
    verify "$DIR"
    # No --drop: mongorestore only inserts, so existing subscribers are preserved.
    mongo_tool mongorestore --archive --gzip --nsInclude 'open5gs.*' < "$DIR/open5gs.archive.gz"
    ;;
  restore-cdrs)
    [ -d "$DIR" ] && [ "${3:-}" = "--yes" ] || die "usage: $0 restore-cdrs DIR --yes"
    verify "$DIR"
    python3 -c 'import sqlite3,json,sys
c=sqlite3.connect("file:%s?mode=ro"%sys.argv[1],uri=True); c.row_factory=sqlite3.Row
print(json.dumps([dict(r) for r in c.execute("select * from cdrs order by id")]))' "$DIR/kamailio.sqlite" \
      | kubectl -n ims exec -i deploy/kamailio-scscf -c scscf -- python3 -c 'import sqlite3,json,sys
rows=json.load(sys.stdin); c=sqlite3.connect("/etc/kamailio/db/kamailio.sqlite",isolation_level=None)
c.execute("BEGIN IMMEDIATE")
if c.execute("select count(*) from cdrs").fetchone()[0]: sys.exit("CDR table is not empty: nothing changed")
for r in rows: c.execute("insert into cdrs(%s) values(%s)"%(",".join(r),",".join("?"*len(r))),list(r.values()))
c.execute("COMMIT"); print("[backup-lab] restored %d CDRs"%len(rows))'
    ;;
  *) sed -n '2,14p' "$0"; exit 1 ;;
esac
