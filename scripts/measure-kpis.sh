#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# Open Telecom Lab — 5G IMS Service Assurance & KPI Engine
# ─────────────────────────────────────────────────────────────────
# Measures real observed signaling and user-plane media KPIs:
#   1. SIP Signaling KPIs: PDD (Post-Dial Delay), CST (Call Setup Time), CSSR.
#   2. RTP Media Assurance: RFC 3550 Jitter, Packet Loss, Sequence Continuity, Inter-arrival Stats.
#   3. Voice Quality Telemetry: R-factor and Estimated MOS (ITU-T G.107 E-model).
# Supports:
#   bash scripts/measure-kpis.sh             # Measure domestic & roaming calls
#   bash scripts/measure-kpis.sh domestic    # Measure domestic call only (UE1 <-> UE2)
#   bash scripts/measure-kpis.sh roaming     # Measure roaming call only (UE1 <-> UE3)
#   bash scripts/measure-kpis.sh --json      # Output machine-readable JSON
#
# Each call type is dialled KPI_CALLS times (default 3) and CSSR is answered / dialled. The
# targets are in ims_checks.py. Exit code: 0 when every KPI passed, 1 when one failed or could
# not be measured. The result is also copied to the kind node, where the exporter reads it.
# ─────────────────────────────────────────────────────────────────

set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    exec sudo bash "$0" "$@"
fi

TARGET="${1:-all}"
FORMAT="table"

if [ "${TARGET}" = "--json" ] || [ "${TARGET}" = "json" ]; then
    FORMAT="json"
    TARGET="all"
elif [ "${2:-}" = "--json" ] || [ "${2:-}" = "json" ]; then
    FORMAT="json"
fi

export FORMAT
export TARGET

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Ensure UERANSIM gNodeBs & UEs are running before measuring KPIs
# (no "ip netns list | grep -q": with pipefail that can fail although the namespace exists)
NAMESPACES="$(ip netns list 2>/dev/null || true)"
if [[ "${NAMESPACES}" != *ueransim-602030000000001-ims-psi2* ||
      "${NAMESPACES}" != *ueransim-602040000000002-ims-psi2* ||
      "${NAMESPACES}" != *ueransim-602030000000003-ims-psi2* ]]; then
    echo "[!] UERANSIM UE network namespaces not found. Starting gNodeBs and UEs..." >&2
    bash "${SCRIPT_DIR}/run-gnb.sh" all >/dev/null 2>&1 || true
    bash "${SCRIPT_DIR}/run-ue.sh" all >&2
fi

ALLO_SCRIPT_DIR="${SCRIPT_DIR}" python3 - <<'EOF'
import sys, os, socket, re, time, threading, json, subprocess
sys.path.insert(0, os.environ["ALLO_SCRIPT_DIR"])
from ims_checks import analyze_rtp, kpi_report, kpi_result

FORMAT = os.environ.get("FORMAT", "table")
TARGET = os.environ.get("TARGET", "all")

PCSCF_IP = "10.46.0.1"
SIP_PORT = 5060
RTP_PORT = 10000
NUM_PACKETS = 25
KPI_CALLS = max(1, int(os.environ.get("KPI_CALLS", 3)))
PACKET_INTERVAL = 0.020  # 20ms G.711 PCMU framing

UE_MAP = {
    "ue1": {"name": "UE1 (Egypt 602/03)", "imsi": "602030000000001", "pass": "password123", "plmn": "602/03 (Home)"},
    "ue2": {"name": "UE2 (Egypt 602/04)", "imsi": "602040000000002", "pass": "password123", "plmn": "602/04 (Home)"},
    "ue3": {"name": "UE3 (Bosnia 218/90 Roaming)", "imsi": "602030000000003", "pass": "password123", "plmn": "218/90 (Roaming)"}
}

def get_ue_ip(imsi):
    ns = f"ueransim-{imsi}-ims-psi2"
    res = subprocess.run(f"ip netns exec {ns} ip -4 addr show uesimtun0 2>/dev/null", shell=True, capture_output=True, text=True)
    m = re.search(r"inet ([0-9.]+)", res.stdout)
    if not m:
        raise RuntimeError(f"Could not discover IMS IP in namespace {ns}")
    return m.group(1), ns

def register_ue(ue_key):
    info = UE_MAP[ue_key]
    ip, ns = get_ue_ip(info["imsi"])
    script = f"""import socket, re, hashlib, time, sys
def make_digest(u, p, r, n, uri, m):
    ha1 = hashlib.md5(f'{{u}}:{{r}}:{{p}}'.encode()).hexdigest()
    ha2 = hashlib.md5(f'{{m}}:{{uri}}'.encode()).hexdigest()
    resp = hashlib.md5(f'{{ha1}}:{{n}}:{{ha2}}'.encode()).hexdigest()
    return f'Digest username="{{u}}", realm="{{r}}", nonce="{{n}}", uri="{{uri}}", response="{{resp}}", algorithm=MD5'

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xA0)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('{ip}', {SIP_PORT}))
s.settimeout(4.0)

cseq_base = int(time.time())
call_id = f'reg-kpi-{ue_key}-{{cseq_base}}@{ip}'
req1 = ('REGISTER sip:ims.lab SIP/2.0\\r\\n'
        f'Via: SIP/2.0/UDP {ip}:{SIP_PORT};rport;branch=z9hG4bK-reg-{ue_key}-1\\r\\n'
        'Max-Forwards: 70\\r\\n'
        f'From: <sip:{ue_key}@ims.lab>;tag=kpi_{ue_key}_1\\r\\n'
        f'To: <sip:{ue_key}@ims.lab>\\r\\n'
        f'Call-ID: {{call_id}}\\r\\n'
        f'CSeq: {{cseq_base}} REGISTER\\r\\n'
        f'Contact: <sip:{ue_key}@{ip}:{SIP_PORT}>\\r\\n'
        'Expires: 3600\\r\\nContent-Length: 0\\r\\n\\r\\n')
s.sendto(req1.encode(), ('{PCSCF_IP}', {SIP_PORT}))
resp1, _ = s.recvfrom(4096)
resp1_str = resp1.decode('latin1')
nonce = re.search(r'nonce="([^"]+)"', resp1_str).group(1)
realm = re.search(r'realm="([^"]+)"', resp1_str).group(1)
auth_hdr = make_digest('{ue_key}', '{info["pass"]}', realm, nonce, 'sip:ims.lab', 'REGISTER')

req2 = ('REGISTER sip:ims.lab SIP/2.0\\r\\n'
        f'Via: SIP/2.0/UDP {ip}:{SIP_PORT};rport;branch=z9hG4bK-reg-{ue_key}-2\\r\\n'
        'Max-Forwards: 70\\r\\n'
        f'From: <sip:{ue_key}@ims.lab>;tag=kpi_{ue_key}_1\\r\\n'
        f'To: <sip:{ue_key}@ims.lab>\\r\\n'
        f'Call-ID: {{call_id}}\\r\\n'
        f'CSeq: {{cseq_base+1}} REGISTER\\r\\n'
        f'Contact: <sip:{ue_key}@{ip}:{SIP_PORT}>\\r\\n'
        f'Authorization: {{auth_hdr}}\\r\\n'
        'Expires: 3600\\r\\nContent-Length: 0\\r\\n\\r\\n')
s.sendto(req2.encode(), ('{PCSCF_IP}', {SIP_PORT}))
resp2, _ = s.recvfrom(4096)
assert '200 OK' in resp2.decode('latin1')
"""
    tmp_path = f"/tmp/kpi_reg_{ue_key}.py"
    with open(tmp_path, "w") as f:
        f.write(script)
    res = subprocess.run(f"ip netns exec {ns} python3 {tmp_path}", shell=True, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Registration failed for {ue_key}: {res.stderr}")

def measure_call(caller_key, callee_key):
    """One call. Returns what was measured; "error" says what went wrong, if anything."""
    caller_info = UE_MAP[caller_key]
    callee_info = UE_MAP[callee_key]
    caller_ip, caller_ns = get_ue_ip(caller_info["imsi"])
    callee_ip, callee_ns = get_ue_ip(callee_info["imsi"])
    call_seq = int(time.time() * 1000) % 2000000000  # CSeq is a 31-bit number

    callee_script = f"""import socket, re, time, threading, json, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xA0)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('{callee_ip}', {SIP_PORT}))
s.settimeout(12.0)

rtp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
rtp_sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
rtp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
rtp_sock.bind(('{callee_ip}', {RTP_PORT}))
rtp_sock.settimeout(1.0)  # silence this long means the stream is over

print('ready', flush=True)
invite_data, addr = s.recvfrom(4096)
invite_str = invite_data.decode('latin1')

vias = re.findall(r'Via: ([^\\r\\n]+)', invite_str)
from_hdr = re.search(r'From: ([^\\r\\n]+)', invite_str).group(1)
to_hdr = re.search(r'To: ([^\\r\\n]+)', invite_str).group(1)
call_id = re.search(r'Call-ID: ([^\\r\\n]+)', invite_str).group(1)
cseq = re.search(r'CSeq: ([^\\r\\n]+)', invite_str).group(1)
cseq_num = cseq.split()[0]
rr_hdrs = re.findall(r'Record-Route: ([^\\r\\n]+)', invite_str)
sdp_ip = re.search(r'c=IN IP4 ([0-9.]+)', invite_str).group(1)
sdp_port = int(re.search(r'm=audio ([0-9]+)', invite_str).group(1))

via_block = '\\r\\n'.join([f'Via: {{v}}' for v in vias]) + '\\r\\n'
rr_block = ('\\r\\n'.join([f'Record-Route: {{r}}' for r in rr_hdrs]) + '\\r\\n') if rr_hdrs else ''

ringing = ('SIP/2.0 180 Ringing\\r\\n'
           f'{{via_block}}{{rr_block}}'
           f'From: {{from_hdr}}\\r\\nTo: {{to_hdr}};tag=callee-tag-{callee_key}\\r\\n'
           f'Call-ID: {{call_id}}\\r\\nCSeq: {{cseq_num}} INVITE\\r\\n'
           f'Contact: <sip:{callee_key}@{callee_ip}:{SIP_PORT}>\\r\\n'
           'Content-Length: 0\\r\\n\\r\\n')
s.sendto(ringing.encode(), addr)
time.sleep(0.05)

sdp = ('v=0\\r\\n'
       f'o={callee_key} 2890844527 2890844527 IN IP4 {callee_ip}\\r\\n'
       's=Vo5G Session\\r\\nc=IN IP4 {callee_ip}\\r\\nt=0 0\\r\\n'
       f'm=audio {RTP_PORT} RTP/AVP 0 8\\r\\n'
       'a=rtpmap:0 PCMU/8000\\r\\na=rtpmap:8 PCMA/8000\\r\\na=sendrecv\\r\\n')

ok200 = ('SIP/2.0 200 OK\\r\\n'
         f'{{via_block}}{{rr_block}}'
         f'From: {{from_hdr}}\\r\\nTo: {{to_hdr}};tag=callee-tag-{callee_key}\\r\\n'
         f'Call-ID: {{call_id}}\\r\\nCSeq: {{cseq_num}} INVITE\\r\\n'
         f'Contact: <sip:{callee_key}@{callee_ip}:{SIP_PORT}>\\r\\n'
         'Content-Type: application/sdp\\r\\n'
         f'Content-Length: {{len(sdp)}}\\r\\n\\r\\n{{sdp}}')
s.sendto(ok200.encode(), addr)

ack_data, _ = s.recvfrom(4096)

rx_packets = []
def rtp_receiver():
    while len(rx_packets) < {NUM_PACKETS}:
        try:
            pkt, _ = rtp_sock.recvfrom(512)
            arr_t = time.time()
            seq = int.from_bytes(pkt[2:4], 'big')
            ts = int.from_bytes(pkt[4:8], 'big')
            rx_packets.append({{'seq': seq, 'ts': ts, 'arr': arr_t}})
        except:
            break

rx_thread = threading.Thread(target=rtp_receiver)
rx_thread.start()

for i in range({NUM_PACKETS}):
    rtp_pkt = b'\\x80\\x00' + i.to_bytes(2, 'big') + (i*160).to_bytes(4, 'big') + b'\\x12\\x34\\x56\\x78' + (b'RTP-VOICE-PAYLOAD-' + f'{callee_key}'.encode() + b'-' + str(i).encode()).ljust(160, b'\\x00')
    rtp_sock.sendto(rtp_pkt, (sdp_ip, sdp_port))
    time.sleep(0.02)

rx_thread.join(timeout=3.0)
with open('/tmp/kpi_callee_res.json', 'w') as f:
    json.dump({{'rx_packets': rx_packets}}, f)

bye_data, bye_addr = s.recvfrom(4096)
bye_str = bye_data.decode('latin1')
bye_vias = re.findall(r'Via: ([^\\r\\n]+)', bye_str)
bye_via_block = '\\r\\n'.join([f'Via: {{v}}' for v in bye_vias]) + '\\r\\n'
bye_cseq = re.search(r'CSeq: ([^\\r\\n]+)', bye_str).group(1)

bye_ok = ('SIP/2.0 200 OK\\r\\n'
          f'{{bye_via_block}}'
          f'From: {{from_hdr}}\\r\\nTo: {{to_hdr}};tag=callee-tag-{callee_key}\\r\\n'
          f'Call-ID: {{call_id}}\\r\\nCSeq: {{bye_cseq}}\\r\\n'
          'Content-Length: 0\\r\\n\\r\\n')
s.sendto(bye_ok.encode(), bye_addr)
"""

    caller_script = f"""import socket, re, time, threading, json, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xA0)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('{caller_ip}', {SIP_PORT}))
s.settimeout(8.0)

rtp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
rtp_sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
rtp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
rtp_sock.bind(('{caller_ip}', {RTP_PORT}))
rtp_sock.settimeout(1.0)  # silence this long means the stream is over

sdp = ('v=0\\r\\n'
       f'o={caller_key} 2890844526 2890844526 IN IP4 {caller_ip}\\r\\n'
       's=Vo5G Session\\r\\nc=IN IP4 {caller_ip}\\r\\nt=0 0\\r\\n'
       f'm=audio {RTP_PORT} RTP/AVP 0 8\\r\\n'
       'a=rtpmap:0 PCMU/8000\\r\\na=rtpmap:8 PCMA/8000\\r\\na=sendrecv\\r\\n')

call_id = f'call-kpi-{int(time.time())}-{call_seq}@{caller_ip}'
invite = ('INVITE sip:{callee_key}@ims.lab SIP/2.0\\r\\n'
          f'Via: SIP/2.0/UDP {caller_ip}:{SIP_PORT};rport;branch=z9hG4bK-kpi-inv-{call_seq}\\r\\n'
          'Max-Forwards: 70\\r\\n'
          f'From: <sip:{caller_key}@ims.lab>;tag=caller-tag-{caller_key}\\r\\n'
          f'To: <sip:{callee_key}@ims.lab>\\r\\n'
          f'Call-ID: {{call_id}}\\r\\n'
          f'CSeq: {call_seq} INVITE\\r\\n'
          f'Contact: <sip:{caller_key}@{caller_ip}:{SIP_PORT}>\\r\\n'
          'Content-Type: application/sdp\\r\\n'
          f'Content-Length: {{len(sdp)}}\\r\\n\\r\\n{{sdp}}')

t_invite = time.time()
s.sendto(invite.encode(), ('{PCSCF_IP}', {SIP_PORT}))

t_180 = None
t_200 = None
to_tag = ''
rr_hdrs = []
contact_tgt = 'sip:{callee_key}@{callee_ip}:{SIP_PORT}'
sdp_ip = '{PCSCF_IP}'
sdp_port = {RTP_PORT}

while t_200 is None:
    resp, addr = s.recvfrom(4096)
    resp_str = resp.decode('latin1')
    first_line = resp_str.split('\\r\\n')[0]
    if int(first_line.split()[1]) >= 300:
        sys.exit(f'INVITE answered with {{first_line}}')
    if '180 Ringing' in first_line and t_180 is None:
        t_180 = time.time()
    if '200 OK' in first_line:
        t_200 = time.time()
        to_m = re.search(r'To: <sip:{callee_key}@ims.lab>;tag=([^\\r\\n;]+)', resp_str)
        if to_m: to_tag = to_m.group(1)
        rr_hdrs = re.findall(r'Record-Route: ([^\\r\\n]+)', resp_str)
        ct_m = re.search(r'Contact: <([^>]+)>', resp_str)
        if ct_m: contact_tgt = ct_m.group(1)
        sdp_m_ip = re.search(r'c=IN IP4 ([0-9.]+)', resp_str)
        if sdp_m_ip: sdp_ip = sdp_m_ip.group(1)
        sdp_m_port = re.search(r'm=audio ([0-9]+)', resp_str)
        if sdp_m_port: sdp_port = int(sdp_m_port.group(1))

route_hdrs = list(reversed(rr_hdrs))
route_block = ('\\r\\n'.join([f'Route: {{r}}' for r in route_hdrs]) + '\\r\\n') if route_hdrs else ''

ack = (f'ACK {{contact_tgt}} SIP/2.0\\r\\n'
       f'Via: SIP/2.0/UDP {caller_ip}:{SIP_PORT};rport;branch=z9hG4bK-kpi-ack-{call_seq}\\r\\n'
       f'{{route_block}}'
       'Max-Forwards: 70\\r\\n'
       f'From: <sip:{caller_key}@ims.lab>;tag=caller-tag-{caller_key}\\r\\n'
       f'To: <sip:{callee_key}@ims.lab>;tag={{to_tag}}\\r\\n'
       f'Call-ID: {{call_id}}\\r\\n'
       f'CSeq: {call_seq} ACK\\r\\n'
       f'Contact: <sip:{caller_key}@{caller_ip}:{SIP_PORT}>\\r\\n'
       'Content-Length: 0\\r\\n\\r\\n')
s.sendto(ack.encode(), ('{PCSCF_IP}', {SIP_PORT}))

rx_packets = []
def rtp_receiver():
    while len(rx_packets) < {NUM_PACKETS}:
        try:
            pkt, _ = rtp_sock.recvfrom(512)
            arr_t = time.time()
            seq = int.from_bytes(pkt[2:4], 'big')
            ts = int.from_bytes(pkt[4:8], 'big')
            rx_packets.append({{'seq': seq, 'ts': ts, 'arr': arr_t}})
        except:
            break

rx_thread = threading.Thread(target=rtp_receiver)
rx_thread.start()

for i in range({NUM_PACKETS}):
    rtp_pkt = b'\\x80\\x00' + i.to_bytes(2, 'big') + (i*160).to_bytes(4, 'big') + b'\\x87\\x65\\x43\\x21' + (b'RTP-VOICE-PAYLOAD-' + f'{caller_key}'.encode() + b'-' + str(i).encode()).ljust(160, b'\\x00')
    rtp_sock.sendto(rtp_pkt, (sdp_ip, sdp_port))
    time.sleep(0.02)

rx_thread.join(timeout=3.0)
# Saved before the BYE, so a failing BYE does not hide what was measured
pdd_ms = round((t_180 - t_invite) * 1000.0, 2) if t_180 else None
cst_ms = round((t_200 - t_invite) * 1000.0, 2)
with open('/tmp/kpi_caller_res.json', 'w') as f:
    json.dump({{'pdd_ms': pdd_ms, 'cst_ms': cst_ms, 'rx_packets': rx_packets}}, f)
time.sleep(0.3)

bye = (f'BYE {{contact_tgt}} SIP/2.0\\r\\n'
       f'Via: SIP/2.0/UDP {caller_ip}:{SIP_PORT};rport;branch=z9hG4bK-kpi-bye-{call_seq}\\r\\n'
       f'{{route_block}}'
       'Max-Forwards: 70\\r\\n'
       f'From: <sip:{caller_key}@ims.lab>;tag=caller-tag-{caller_key}\\r\\n'
       f'To: <sip:{callee_key}@ims.lab>;tag={{to_tag}}\\r\\n'
       f'Call-ID: {{call_id}}\\r\\n'
       f'CSeq: {call_seq+1} BYE\\r\\n'
       'Content-Length: 0\\r\\n\\r\\n')
s.sendto(bye.encode(), ('{PCSCF_IP}', {SIP_PORT}))
bye_resp, _ = s.recvfrom(4096)
"""

    with open(f"/tmp/kpi_callee_{callee_key}.py", "w") as f:
        f.write(callee_script)
    with open(f"/tmp/kpi_caller_{caller_key}.py", "w") as f:
        f.write(caller_script)

    for side in ("caller", "callee"):  # never read a previous call's result
        if os.path.exists(f"/tmp/kpi_{side}_res.json"):
            os.remove(f"/tmp/kpi_{side}_res.json")

    result = {"error": None}
    callee_proc = subprocess.Popen(["ip", "netns", "exec", callee_ns, "python3", f"/tmp/kpi_callee_{callee_key}.py"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    callee_proc.stdout.readline()  # "ready": it listens now
    try:
        caller = subprocess.run(["ip", "netns", "exec", caller_ns, "python3", f"/tmp/kpi_caller_{caller_key}.py"],
                                capture_output=True, text=True, timeout=30.0)
        if caller.returncode != 0:
            result["error"] = (caller.stderr.strip().splitlines() or ["caller failed"])[-1]
        elif callee_proc.wait(timeout=10.0) != 0:
            result["error"] = "callee failed"
    except subprocess.TimeoutExpired:
        result["error"] = "call timed out"
    finally:
        callee_proc.kill()
        callee_proc.wait()

    def side_result(name):
        try:
            with open(f"/tmp/kpi_{name}_res.json") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    caller_data, callee_data = side_result("caller"), side_result("callee")
    if caller_data:
        result.update(pdd_ms=caller_data["pdd_ms"], cst_ms=caller_data["cst_ms"],
                      reverse=analyze_rtp(caller_data["rx_packets"], NUM_PACKETS))
    if callee_data:
        result["forward"] = analyze_rtp(callee_data["rx_packets"], NUM_PACKETS)
    return result

def measure_call_kpis(caller_key, callee_key, label):
    attempts = []
    for _ in range(KPI_CALLS):
        try:
            attempts.append(measure_call(caller_key, callee_key))
        except Exception as e:
            attempts.append({"error": str(e)})
        time.sleep(0.3)
    result = kpi_result(label, attempts)
    for side, key in (("caller", caller_key), ("callee", callee_key)):
        result[side] = f"{key}@ims.lab ({UE_MAP[key]['name']})"
        result[f"{side}_plmn"] = UE_MAP[key]["plmn"]
    return result

wanted = []
if TARGET in ["all", "domestic", "ue1-ue2"]:
    wanted.append(("ue1", "ue2", "Domestic Vo5G IMS Voice Call"))
if TARGET in ["all", "roaming", "ue1-ue3"]:
    wanted.append(("ue1", "ue3", "Inter-PLMN Roaming Vo5G IMS Voice Call"))
if not wanted:
    sys.exit(f"Unknown target '{TARGET}'. Use all, domestic or roaming.")

for u in sorted({ue for w in wanted for ue in w[:2]}):
    try:
        register_ue(u)
    except Exception as e:
        print(f"[!] {e}", file=sys.stderr)  # its calls will fail and count against CSSR
time.sleep(0.3)

results = [measure_call_kpis(*w) for w in wanted]

report = json.dumps(results, indent=2)
try:
    with open('/tmp/kpi-latest.json', 'w') as f:
        f.write(report)
except OSError as e:
    print(f"[!] Could not write /tmp/kpi-latest.json: {e}", file=sys.stderr)

# The exporter pod sees the /tmp of the kind node, not of this host
NODE = "open5gs-cluster-control-plane"
for runtime in ("docker", "podman"):
    try:
        copy = subprocess.run([runtime, "exec", "-i", NODE, "sh", "-c",
                               "cat > /tmp/kpi-latest.json.new && mv /tmp/kpi-latest.json.new /tmp/kpi-latest.json"],
                              input=report, capture_output=True, text=True, timeout=10)
        if copy.returncode == 0:
            break
    except (OSError, subprocess.TimeoutExpired):
        pass
else:
    print("[!] The kind node was not reachable: Prometheus will show no data for these KPIs.", file=sys.stderr)

passed = all(r["overall_status"] == "PASS" for r in results)
if FORMAT == "json":
    print(report)
    sys.exit(0 if passed else 1)

GREEN, RED, BOLD, NC = "\033[32m", "\033[31m", "\033[1m", "\033[0m"
LINE = "═" * 95
print(f"{LINE}\n  5G-IMS-Lab Service Assurance & KPI Report\n{LINE}")
for r in results:
    print(f"\n{BOLD}▶ {r['call_type']}{NC}")
    print(f"  Caller: {r['caller']} [PLMN: {r['caller_plmn']}]")
    print(f"  Callee: {r['callee']} [PLMN: {r['callee_plmn']}]")
    for ok, text in kpi_report([r], expected=[r["call_type"]]):
        print(f"  {GREEN + '[✓]' if ok else RED + '[✗]'}{NC} {text.split(': ', 1)[1]}")
    print(f"  {r['voice_quality']['methodology']}")

print(f"\n{LINE}")
print(f"  {GREEN}[✓] ALL KPI TARGETS MET{NC}" if passed else f"  {RED}[✗] SOME KPI TARGETS WERE MISSED{NC}")
print(LINE)
sys.exit(0 if passed else 1)
EOF
