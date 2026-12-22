#!/usr/bin/env bash
# verify-isolation.sh - checks on the running lab that subscribers cannot reach the core and
# that the cluster enforces the NetworkPolicies. It only opens connections, it changes nothing.
#
#   sudo bash scripts/verify-isolation.sh       (needs the UEs: sudo bash scripts/run-ue.sh all)
set -uo pipefail
if [ "${EUID}" -ne 0 ]; then exec sudo bash "$0" "$@"; fi
NODE=172.19.0.2
UE_NS=ueransim-602030000000001
failed=0
result() { if [ "$1" = 0 ]; then echo "  [✓] $2"; else echo "  [✗] $2"; failed=1; fi; }

TCP='import socket,sys
s=socket.socket(); s.settimeout(3)
sys.exit(0 if s.connect_ex((sys.argv[1],int(sys.argv[2])))==0 else 1)'
from_ue() { ip netns exec "${UE_NS}-$1" python3 -c "$TCP" "$2" "$3" 2>/dev/null; }
from_ims_pod() { kubectl -n ims exec deploy/kamailio-icscf -- python3 -c "$TCP" "$1" "$2" >/dev/null 2>&1; }
from_udr() { kubectl -n open5gs exec deploy/open5gs-udr -- timeout 3 bash -c "</dev/tcp/$1/$2" >/dev/null 2>&1; }

echo "NetworkPolicies between pods"
from_udr mongodb 27017;                    result $? "UDR -> MongoDB is allowed"
from_ims_pod kubernetes.default 443;       result $? "an IMS pod has a working network (control)"
! from_ims_pod mongodb.open5gs 27017;      result $? "IMS pod -> MongoDB is blocked"
! from_ims_pod open5gs-nrf.open5gs 7777;   result $? "IMS pod -> NRF is blocked"

echo "Subscriber traffic (UE1)"
if ! ip netns list | grep "${UE_NS}-ims-psi2" >/dev/null; then
    result 1 "UE1 is not running, nothing could be checked"; exit 1
fi
mongo_pod="$(kubectl -n open5gs get pod mongodb-0 -o jsonpath='{.status.podIP}')"
mongo_svc="$(kubectl -n open5gs get svc mongodb -o jsonpath='{.spec.clusterIP}')"
# A closed port would look like a blocked one, so check that something listens
[ -n "${mongo_pod}" ] && [ -n "${mongo_svc}" ]; result $? "MongoDB has an address (control)"
for port in 6443 10250 9100 30090; do
    python3 -c "$TCP" "${NODE}" "${port}"; result $? "the host reaches ${NODE}:${port} (control)"
done
for dnn in ims-psi2 internet-psi1; do
    ip netns exec "${UE_NS}-${dnn}" ping -c 2 -W 2 "10.4$([ "$dnn" = ims-psi2 ] && echo 6 || echo 5).0.1" >/dev/null 2>&1
    result $? "${dnn}: the user plane works (control)"
    for target in "${mongo_pod} 27017 MongoDB-pod" "${mongo_svc} 27017 MongoDB-service" "${NODE} 6443 Kubernetes-API" \
                  "${NODE} 10250 kubelet" "${NODE} 9100 exporter" "${NODE} 30090 Prometheus"; do
        read -r host port name <<<"$target"
        ! from_ue "$dnn" "$host" "$port"; result $? "${dnn} -> ${name} is blocked"
    done
done
ip netns exec "${UE_NS}-ims-psi2" python3 -c '
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(3); s.connect(("10.46.0.1",5060)); me=s.getsockname()
s.send(f"OPTIONS sip:10.46.0.1 SIP/2.0\r\nVia: SIP/2.0/UDP {me[0]}:{me[1]};rport;branch=z9hG4bK-iso\r\nMax-Forwards: 70\r\nFrom: <sip:ue1@ims.lab>;tag=i\r\nTo: <sip:10.46.0.1>\r\nCall-ID: iso@{me[0]}\r\nCSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n".encode())
assert b"200" in s.recv(2048)' 2>/dev/null
result $? "ims-psi2 -> P-CSCF SIP is allowed"

[ "$failed" = 0 ] && echo "Isolation works." || echo "Isolation is NOT complete, see [✗] above."
exit "$failed"
