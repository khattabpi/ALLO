#!/bin/bash
# Usage: bash tests/fake_lab/mongo.sh podman|docker backup|lost-secret
# Moves a MongoDB without authentication to one with it, using the real mongo-lib.sh and
# backup-lab.sh. "kubectl" is replaced by a shim that talks to a container without network.
set -eu
runtime="$1"; scenario="$2"; name="allo-mongo-test-$$"
cd "$(dirname "$0")/../.."
work="$(mktemp -d)"; mkdir "$work/bin"
trap '"$runtime" rm -f "$name" >/dev/null 2>&1; "$runtime" volume rm "$name" >/dev/null 2>&1; rm -rf "$work"' EXIT
cat > "$work/bin/kubectl" <<SHIM
#!/bin/bash
case "\$*" in
    *"get secret mongodb-auth"*) test -f "$work/secret" ;;
    "create -f -") cat > "$work/secret" ;;
    "-n open5gs exec"*) while [ "\$1" != -- ]; do shift; done; shift; exec "$runtime" exec -i "$name" "\$@" ;;
    "-n ims exec"*) python3 -c 'import sqlite3,sys; c=sqlite3.connect("$work/cdr"); c.execute("create table if not exists cdrs(id)"); c.commit()'
                    cat "$work/cdr" ;;
    *) echo "unexpected: kubectl \$*" >&2; exit 1 ;;
esac
SHIM
chmod +x "$work/bin/kubectl"
export PATH="$work/bin:$PATH" CHARGING_DB_PATH=/nonexistent CHARGING_LEDGER_FILE=/nonexistent
source scripts/mongo-lib.sh
secret() { sed -n "s/^  $1: \"\(.*\)\"/\1/p" "$work/secret"; }
start() { # MONGOD_ARGS...
    "$runtime" rm -f -t 20 "$name" >/dev/null 2>&1 || true
    local env=()
    [ -f "$work/secret" ] && env=(-e "MONGO_ROOT_PASSWORD=$(secret root-password)" -e "MONGO_OPEN5GS_PASSWORD=$(secret open5gs-password)")
    "$runtime" run -d --network none --name "$name" -v "$name:/data/db" "${env[@]}" docker.io/library/mongo:8.0 "$@" >/dev/null
    for _ in $(seq 100); do "$runtime" exec "$name" mongosh --quiet --eval 1 >/dev/null 2>&1 && return; sleep 0.2; done
    "$runtime" logs "$name" | tail -5; exit 1
}
count() { mongo_eval 'db.getSiblingDB("open5gs").subscribers.countDocuments()'; }
as_open5gs() { "$runtime" exec "$name" mongosh --quiet "$(secret db-uri | sed 's/@mongodb:/@127.0.0.1:/')" --eval "$1"; }
check() { if [ "$2" = "$3" ]; then echo "ok: $1"; else echo "FAILED: $1 (got '$2', expected '$3')"; exit 1; fi; }

start --bind_ip_all                                     # a cluster from before authentication
mongo_eval 'const s=db.getSiblingDB("open5gs").subscribers; for (const i of [1,2,3]) s.insertOne({imsi:"60203000000000"+i, note:"mine"})' >/dev/null
check "old cluster is readable" "$(count)" 3
if [ "$scenario" = backup ]; then
    bash scripts/backup-lab.sh backup "$work/old" >/dev/null; check "old cluster can be backed up" $? 0
fi

mongo_ensure_secret                                     # what start-lab.sh does
cp "$work/secret" "$work/secret.first"; mongo_ensure_secret
check "the Secret is created once" "$(cmp "$work/secret" "$work/secret.first" && echo same)" same
start --auth --bind_ip_all
mongo_ensure_users; mongo_ensure_users
check "subscribers are still there" "$(count)" 3
if [ "$scenario" = backup ]; then
    check "no access without a login" "$("$runtime" exec "$name" mongosh --quiet open5gs --eval 'try{db.subscribers.countDocuments()}catch(e){"denied"}')" denied
    check "open5gs can ping, read and write" "$(as_open5gs 'db.getSiblingDB("admin").runCommand({ping:1}).ok; db.subscribers.updateOne({imsi:"602030000000001"},{$set:{sqn:5}}).modifiedCount')" 1
    check "open5gs is not an administrator" "$(as_open5gs 'try{db.getSiblingDB("admin").getUsers().users.length}catch(e){"denied"}')" denied

    bash scripts/backup-lab.sh backup "$work/new" >/dev/null; check "backup with a login" $? 0
    mongo_eval 'db.getSiblingDB("open5gs").subscribers.deleteOne({imsi:"602030000000002"}).deletedCount' >/dev/null
    bash scripts/backup-lab.sh restore-mongo "$work/new" --yes >/dev/null 2>&1 || true
    check "restore puts the missing subscriber back" "$(count)" 3
else
    rm "$work/secret"; mongo_ensure_secret                  # the Secret was lost: docs/OPERATIONS.md
    start --auth --bind_ip_all
    MONGO_WAIT_TRIES=1 mongo_ensure_users 2>/dev/null && { echo "FAILED: a new Secret must not open old data"; exit 1; }
    start --bind_ip_all
    "$runtime" exec "$name" mongosh --quiet --eval 'db.getSiblingDB("admin").dropUser("root"); db.getSiblingDB("open5gs").dropUser("open5gs")' >/dev/null
    start --auth --bind_ip_all
    mongo_ensure_users
    check "recovered from a lost Secret" "$(count)" 3
fi
echo "ALL OK"
