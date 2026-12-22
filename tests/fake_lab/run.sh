#!/bin/bash
# Usage: unshare -rnmpf --mount-proc --kill-child bash tests/fake_lab/run.sh COMMAND...
# Runs COMMAND against a fake IMS core and the real Python charging service. Everything lives in
# private user, network, mount and process namespaces: no root, no cluster, a private /tmp, and
# no way to see or signal a process of the host.
set -e
[ "$$" = 1 ] || { echo "run this through unshare, see the usage line" >&2; exit 2; }
here="$(cd "$(dirname "$0")" && pwd)"
real_ip="$(command -v ip)"
mount -t tmpfs none /tmp
"$real_ip" link set lo up
for host in 1 11 12 100; do "$real_ip" addr add "10.46.0.${host}/24" dev lo; done

mkdir /tmp/bin
install -m 755 "$here/ip" /tmp/bin/ip
for absent in docker podman kubectl nr-ue nr-gnb pkill; do printf '#!/bin/sh\nexit 1\n' > "/tmp/bin/$absent"; done
chmod 755 /tmp/bin/*
export PATH="/tmp/bin:$PATH" CHARGING_DB_PATH=/tmp/charging.sqlite

python3 "$here/../../scripts/rating-engine.py" init-db > /tmp/init.log 2>&1
python3 "$here/ims_core.py" > /tmp/core.log 2>&1 & core=$!
# NO_CHARGING=1: the charging service is down
if [ -n "${NO_CHARGING:-}" ]; then sleep 600 & else python3 "$here/../../services/charging-server.py" > /tmp/charging.log 2>&1 & fi
charging=$!
for _ in $(seq 50); do
    grep -q ready /tmp/core.log && [ -n "${NO_CHARGING:-}" ] && break
    grep -q ready /tmp/core.log && (: < /dev/tcp/127.0.0.1/8085) 2>/dev/null && break
    sleep 0.1
done
rc=0
"$@" || rc=$?
kill "$core" "$charging"
exit "$rc"
