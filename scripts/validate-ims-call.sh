#!/usr/bin/env bash
# ==============================================================================
# validate-ims-call.sh - Comprehensive Standalone IMS Validation & Diagnostic Tool
#
# Validates:
#   1. Kubernetes IMS Pods & Deployments (P-CSCF, I-CSCF, S-CSCF, RTPEngine)
#   2. Cluster DNS resolution for IMS services
#   3. SIP Proxy Listeners & RTPEngine Control Socket
#   4. Dual UE 5G SA PDU sessions & Dynamic IMS IPv4 allocation
#   5. SIP REGISTER authentication challenge-response (Digest MD5)
#   6. Full SIP Call Dialog (INVITE / 180 / 200 OK / ACK / BYE)
#   7. RTPEngine SDP rewriting & Bidirectional RTP Audio Media Stream (at least 95% received)
# ==============================================================================

set -uo pipefail

if [ "${EUID}" -ne 0 ]; then
    exec sudo bash "$0" "$@"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

PASS="${GREEN}[✓]${NC}"
FAIL="${RED}[✗]${NC}"
WARN="${YELLOW}[!]${NC}"
INFO="${CYAN}[i]${NC}"

TOTAL_CHECKS=0
PASSED_CHECKS=0
FAILED_CHECKS=0

check_pass() {
    echo -e "  ${PASS} $1"
    TOTAL_CHECKS=$((TOTAL_CHECKS + 1))
    PASSED_CHECKS=$((PASSED_CHECKS + 1))
}

check_fail() {
    echo -e "  ${FAIL} $1"
    TOTAL_CHECKS=$((TOTAL_CHECKS + 1))
    FAILED_CHECKS=$((FAILED_CHECKS + 1))
}

# Turns the PASS/FAIL lines of ims_checks.py (measured values only) into checks
report_checks() {
    local status text
    while IFS=$'\t' read -r status text; do
        if [ "${status}" = PASS ]; then check_pass "${text}"; else check_fail "${text}"; fi
    done < <(python3 "${SCRIPT_DIR}/ims_checks.py" "$1" "$2" || printf 'FAIL\t%s\n' "ims_checks.py $1 failed")
}

echo -e "${BOLD}═══════════════════════════════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Open Telecom Lab — IMS / Vo5G Service Layer Full Validation Suite     ${NC}"
echo -e "${BOLD}═══════════════════════════════════════════════════════════════════════${NC}"
echo ""

# 1. Kubernetes Infrastructure Health
echo -e "${BOLD}1. Kubernetes Infrastructure & IMS Pods${NC}"
if kubectl get ns ims >/dev/null 2>&1; then
    check_pass "Kubernetes namespace 'ims' active"
    
    for pod_app in kamailio-pcscf kamailio-icscf kamailio-scscf rtpengine; do
        STATUS=$(kubectl -n ims get pods -l app="${pod_app}" -o jsonpath='{.items[0].status.phase}' 2>/dev/null || echo "NotFound")
        READY=$(kubectl -n ims get pods -l app="${pod_app}" -o jsonpath='{.items[0].status.containerStatuses[0].ready}' 2>/dev/null || echo "false")
        if [ "${STATUS}" = "Running" ] && [ "${READY}" = "true" ]; then
            check_pass "Pod ${pod_app}: Running & Ready"
        else
            check_fail "Pod ${pod_app}: Status=${STATUS}, Ready=${READY}"
        fi
    done
else
    check_fail "Namespace 'ims' not found in cluster"
fi
echo ""

# 2. DNS & Service Endpoint Resolution
echo -e "${BOLD}2. Core DNS & Internal Routing${NC}"
for svc_host in kamailio-scscf.ims.svc.cluster.local kamailio-icscf.ims.svc.cluster.local rtpengine.ims.svc.cluster.local; do
    if kubectl -n ims exec deployment/kamailio-pcscf -- python3 -c "import socket; socket.gethostbyname('${svc_host}')" 2>/dev/null; then
        check_pass "DNS Resolution for ${svc_host}: Resolved successfully"
    else
        check_fail "DNS Resolution for ${svc_host}: Failed"
    fi
done
echo ""

# 3. SIP & Media Interfaces
echo -e "${BOLD}3. SIP & Media Control Interfaces${NC}"
# Check P-CSCF SIP Interface on 10.46.0.1:5060
UE1_NS=$(ip netns list 2>/dev/null | grep -E "ueransim-602030000000001-ims-psi2|ueransim-.*-ims-psi2" | head -n 1 | awk '{print $1}' || echo "ueransim-602030000000001-ims-psi2")
[ -z "${UE1_NS}" ] && UE1_NS="ueransim-602030000000001-ims-psi2"
UE1_IP=$(ip netns exec "${UE1_NS}" ip -4 addr show uesimtun0 2>/dev/null | awk '/inet / {print $2}' | cut -d/ -f1 || echo "")
if [ -n "${UE1_IP}" ] && ip netns exec "${UE1_NS}" python3 -c "
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2.0)
s.sendto(b'OPTIONS sip:10.46.0.1:5060 SIP/2.0\r\nVia: SIP/2.0/UDP ${UE1_IP}:5060;rport;branch=z9hG4bK-diag\r\nMax-Forwards: 70\r\nFrom: <sip:ue1@ims.lab>;tag=chk\r\nTo: <sip:10.46.0.1:5060>\r\nCall-ID: chk@${UE1_IP}\r\nCSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n', ('10.46.0.1', 5060))
resp, _ = s.recvfrom(1024)
assert b'200 OK' in resp
" 2>/dev/null; then
    check_pass "P-CSCF SIP Service operational (10.46.0.1:5060 responding to SIP OPTIONS)"
else
    check_fail "P-CSCF SIP Service not responding on 10.46.0.1:5060"
fi

# Check RTPEngine NG Control Protocol
if python3 -c "
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2.0)
s.sendto(b'1234_1 d7:command4:pinge', ('172.19.0.2', 22222))
resp, _ = s.recvfrom(1024)
assert b'pong' in resp
" 2>/dev/null || kubectl -n ims exec deployment/kamailio-pcscf -- python3 -c "
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2.0)
s.sendto(b'1234_1 d7:command4:pinge', ('127.0.0.1', 22222))
resp, _ = s.recvfrom(1024)
assert b'pong' in resp
" 2>/dev/null; then
    check_pass "RTPEngine NG Media Control Socket operational (22222/UDP: pong received)"
else
    check_fail "RTPEngine NG Media Control Socket: Not responding"
fi
echo ""

# 4. UE Network Namespaces & User Plane Bearers
echo -e "${BOLD}4. 5G SA IMS Bearer Network Namespaces${NC}"
UE_IMSIS=("602030000000001" "602040000000002" "602030000000003")
for ue_idx in 1 2 3; do
    imsi="${UE_IMSIS[$((ue_idx - 1))]}"
    ns="ueransim-${imsi}-ims-psi2"
    if ip netns list | grep -q "${ns}"; then
        check_pass "UE${ue_idx} IMS Namespace '${ns}' active"
        allocated_ip=$(ip netns exec "${ns}" ip -4 addr show 2>/dev/null | awk '/inet 10\.46\./ {print $2}' | cut -d/ -f1 | head -n 1 || echo "")
        if [[ "${allocated_ip}" =~ ^10\.46\. ]]; then
            check_pass "UE${ue_idx} IMS dynamic IPv4 allocated: ${allocated_ip}"
        else
            check_fail "UE${ue_idx} IMS IPv4 allocation missing or invalid: '${allocated_ip}'"
        fi
        if ip netns exec "${ns}" ping -c 2 -W 1 10.46.0.1 >/dev/null 2>&1; then
            check_pass "UE${ue_idx} User Plane GTP-U: Ping to IMS Gateway 10.46.0.1 succeeded"
        else
            check_fail "UE${ue_idx} User Plane GTP-U: Ping to IMS Gateway 10.46.0.1 failed"
        fi
    else
        check_fail "UE${ue_idx} IMS Namespace '${ns}' missing"
    fi
done
echo ""

# 5. End-to-End Call & Media Execution
echo -e "${BOLD}5. End-to-End Multi-PLMN SIP Call & RTPEngine Media Test${NC}"
if [ -f "${SCRIPT_DIR}/test-ims-call.sh" ]; then
    IMS_RESULTS="$(mktemp)"
    IMS_RESULTS_FILE="${IMS_RESULTS}" bash "${SCRIPT_DIR}/test-ims-call.sh" all >/tmp/validate-ims-call.log 2>&1 \
        || echo "  Calls did not all pass, details: /tmp/validate-ims-call.log"
    report_checks calls "${IMS_RESULTS}"
    rm -f "${IMS_RESULTS}"
else
    check_fail "${SCRIPT_DIR}/test-ims-call.sh not found"
fi
echo ""

# Summary
echo -e "${BOLD}═══════════════════════════════════════════════════════════════════════${NC}"
echo -e "${BOLD}  IMS Validation Summary: ${PASSED_CHECKS}/${TOTAL_CHECKS} Passed, ${FAILED_CHECKS} Failed${NC}"
echo -e "${BOLD}═══════════════════════════════════════════════════════════════════════${NC}"

if [ "${FAILED_CHECKS}" -eq 0 ]; then
    echo -e "${GREEN}${BOLD}  >>> ALL IMS / SIP & RTP MEDIA VALIDATIONS PASSED! <<<${NC}"
    exit 0
else
    echo -e "${RED}${BOLD}  >>> SOME IMS CHECKS FAILED! Review output above. <<<${NC}"
    exit 1
fi
