#!/usr/bin/env python3
# ==============================================================================
# telecom-exporter.py - 5G SA Core, IMS & Service Assurance Prometheus Exporter
#
# Exposes OpenMetrics / Prometheus metrics on :9100/metrics across 7 domains:
#   1. Infrastructure & Pod Health (k8s_infra_*)
#   2. 5G Core Control & User Plane (open5gs_5gc_*)
#   3. IMS / Vo5G Signaling (ims_sip_*)
#   4. RTP Media & Proxy Quality (ims_rtp_*)
#   5. Offline Charging & Usage Accounting (charging_*)
#   6. Service Assurance & Voice Quality of Experience (qoe_telecom_*)
#   7. Multi-PLMN Roaming Specific Telemetry (roaming_*)
# ==============================================================================

import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time

PORT = int(os.environ.get("EXPORTER_PORT", 9100))
RTPENGINE_HOST = os.environ.get("RTPENGINE_HOST", "172.19.0.2")
RTPENGINE_PORT = int(os.environ.get("RTPENGINE_PORT", 22222))
PCSCF_HOST = os.environ.get("PCSCF_HOST", "172.19.0.2")
PCSCF_PORT = int(os.environ.get("PCSCF_PORT", 5060))
KPI_FILE = os.environ.get("KPI_FILE", "/tmp/kpi-latest.json")

def query_rtpengine():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    status = 0
    sessions = 0
    active_sessions = 0
    relayed_pkts = 0
    relayed_bytes = 0
    relayed_errors = 0
    try:
        s.sendto(b'1234_1 d7:command4:pinge', (RTPENGINE_HOST, RTPENGINE_PORT))
        pong = s.recvfrom(1024)[0]
        if b'pong' in pong:
            status = 1
        s.sendto(b'1234_2 d7:command10:statisticse', (RTPENGINE_HOST, RTPENGINE_PORT))
        raw = s.recvfrom(4096)[0].decode('latin1')
        m_sess = re.search(r'managedsessionsi(\d+)e', raw)
        m_pkts = re.search(r'relayedpacketsi(\d+)e', raw)
        m_bytes = re.search(r'relayedbytesi(\d+)e', raw)
        m_errs = re.search(r'relayedpacketerrorsi(\d+)e', raw)
        m_cur = re.search(r'sessionstotali(\d+)e', raw)
        if m_sess: sessions = int(m_sess.group(1))
        if m_pkts: relayed_pkts = int(m_pkts.group(1))
        if m_bytes: relayed_bytes = int(m_bytes.group(1))
        if m_errs: relayed_errors = int(m_errs.group(1))
        if m_cur: active_sessions = int(m_cur.group(1))
    except Exception:
        pass
    finally:
        s.close()
    return {
        "status": status,
        "sessions": sessions,
        "active_sessions": active_sessions,
        "relayed_pkts": relayed_pkts,
        "relayed_bytes": relayed_bytes,
        "relayed_errors": relayed_errors
    }

def query_pcscf_status():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    status = 0
    try:
        opt = b'OPTIONS sip:10.46.0.1:5060 SIP/2.0\r\nVia: SIP/2.0/UDP 127.0.0.1:5060;rport;branch=z9hG4bK-chk\r\nMax-Forwards: 70\r\nFrom: <sip:chk@ims.lab>;tag=chk\r\nTo: <sip:10.46.0.1:5060>\r\nCall-ID: chk@127.0.0.1\r\nCSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n'
        s.sendto(opt, (PCSCF_HOST, PCSCF_PORT))
        resp, _ = s.recvfrom(1024)
        if b'200 OK' in resp or b'SIP/2.0' in resp:
            status = 1
    except Exception:
        # Check deployment ready state if direct socket probe is unreachable from pod network
        try:
            out = subprocess.run("kubectl -n ims get deploy/kamailio-pcscf -o jsonpath='{.status.readyReplicas}' 2>/dev/null", shell=True, capture_output=True, text=True).stdout
            status = 1 if out.strip() == "1" else 0
        except Exception:
            status = 0
    finally:
        s.close()
    return status

# Voice prices (setup, per second) from configs/charging/tariffs.yaml. The exporter pod cannot
# reach the charging service on the host, so it prices the CDRs itself with the rules in
# docs/charging/charging-rules.md: each leg by where its own payer is.
DOMESTIC_VOICE = (0.05, 0.02)
UE3_ROAMING_VOICE = (0.10, 0.04)
SUBSCRIBERS = ("sip:ue1@ims.lab", "sip:ue2@ims.lab", "sip:ue3@ims.lab")
ROAMING_SUBSCRIBER = "sip:ue3@ims.lab"

def call_type(caller, callee):
    return "roaming" if ROAMING_SUBSCRIBER in (caller, callee) else "domestic"

def cdr_totals(groups):
    """Calls, seconds and revenue from (caller, callee, calls, seconds, answered calls) rows."""
    t = {"total_cdrs": 0, "total_duration": 0, "domestic_cdrs": 0, "domestic_duration": 0,
         "roaming_cdrs": 0, "roaming_duration": 0, "revenue_domestic": 0.0, "revenue_roaming": 0.0}
    for caller, callee, calls, seconds, answered in groups:
        kind = call_type(caller, callee)
        for prefix in ("total", kind):
            t[f"{prefix}_cdrs"] += calls
            t[f"{prefix}_duration"] += seconds
        if caller not in SUBSCRIBERS:
            continue  # unknown callers are not billed
        roaming_legs = (caller, callee).count(ROAMING_SUBSCRIBER)
        t["revenue_roaming"] += roaming_legs * (answered * UE3_ROAMING_VOICE[0] + seconds * UE3_ROAMING_VOICE[1])
        if caller != ROAMING_SUBSCRIBER:
            t["revenue_domestic"] += answered * DOMESTIC_VOICE[0] + seconds * DOMESTIC_VOICE[1]
    return t

def query_kamailio_scscf():
    out_ul = subprocess.run("kubectl -n ims exec deploy/kamailio-scscf -c scscf -- kamcmd ul.dump 2>/dev/null", shell=True, capture_output=True, text=True).stdout
    aors = re.findall(r'AoR:\s+([^\n\s]+)', out_ul)
    ue_reg = {
        "ue1": 1 if "ue1" in aors else 0,
        "ue2": 1 if "ue2" in aors else 0,
        "ue3": 1 if "ue3" in aors else 0
    }

    out_dlg = subprocess.run("kubectl -n ims exec deploy/kamailio-scscf -c scscf -- kamcmd dlg.list 2>/dev/null", shell=True, capture_output=True, text=True).stdout
    active_dialogs = len(re.findall(r'hash:\s+\d+', out_dlg))

    # Query SQLite CDRs & ACC, one JSON list per line
    cmd_cdr = "kubectl -n ims exec deploy/kamailio-scscf -c scscf -- python3 -c \"import sqlite3, json; con = sqlite3.connect('/etc/kamailio/db/kamailio.sqlite'); q = lambda s: print(json.dumps(con.execute(s).fetchall())); q('SELECT caller, callee, COUNT(*), COALESCE(SUM(duration),0), COALESCE(SUM(duration > 0),0) FROM cdrs GROUP BY caller, callee'); q('SELECT caller, callee, duration FROM cdrs ORDER BY id DESC LIMIT 2'); q('SELECT method, COUNT(*) FROM acc GROUP BY method')\" 2>/dev/null"
    out_cdr = subprocess.run(cmd_cdr, shell=True, capture_output=True, text=True).stdout
    results = []
    for line in out_cdr.splitlines():
        try:
            results.append(json.loads(line))
        except ValueError:
            pass
    groups, recent, methods = (results + [[], [], []])[:3]

    totals = cdr_totals(groups)
    sip_methods = {"REGISTER": 0, "INVITE": 0, "BYE": 0, "ACK": 0}
    sip_methods.update({m: n for m, n in methods if m in sip_methods})
    last_calls = []
    for caller, callee, duration in recent:
        # SIP URIs are untrusted: keep them valid inside a label value
        clr, cle = (re.sub(r'[\\"\n]', "_", str(v)) for v in (caller, callee))
        last_calls.append({"caller": clr, "callee": cle, "duration": int(duration),
                           "call_type": call_type(caller, callee)})

    return {
        "registered_subscribers": len(aors),
        "ue_reg": ue_reg,
        "active_dialogs": active_dialogs,
        **totals,
        "sip_methods": sip_methods,
        "last_calls": last_calls
    }

def query_k8s_infra():
    pods_data = []
    try:
        out = subprocess.run("kubectl get pods -n open5gs -o json 2>/dev/null", shell=True, capture_output=True, text=True).stdout
        if out:
            data = json.loads(out)
            for item in data.get("items", []):
                name = item["metadata"]["name"]
                app = item["metadata"].get("labels", {}).get("app", name)
                phase = 1 if item["status"].get("phase") == "Running" else 0
                ready = 1 if all(c.get("ready", False) for c in item["status"].get("containerStatuses", [])) else 0
                restarts = sum(c.get("restartCount", 0) for c in item["status"].get("containerStatuses", []))
                pods_data.append({"namespace": "open5gs", "name": name, "app": app, "phase": phase, "ready": ready, "restarts": restarts})

        out_ims = subprocess.run("kubectl get pods -n ims -o json 2>/dev/null", shell=True, capture_output=True, text=True).stdout
        if out_ims:
            data_ims = json.loads(out_ims)
            for item in data_ims.get("items", []):
                name = item["metadata"]["name"]
                app = item["metadata"].get("labels", {}).get("app", name)
                phase = 1 if item["status"].get("phase") == "Running" else 0
                ready = 1 if all(c.get("ready", False) for c in item["status"].get("containerStatuses", [])) else 0
                restarts = sum(c.get("restartCount", 0) for c in item["status"].get("containerStatuses", []))
                pods_data.append({"namespace": "ims", "name": name, "app": app, "phase": phase, "ready": ready, "restarts": restarts})
    except Exception:
        pass
    return pods_data

def command_count(cmd):
    """First integer printed by a counting command (pgrep -c / grep -c), else 0.

    These tools print "0" and exit non-zero when nothing matches, so a shell
    "|| echo 0" fallback would produce "0\n0" and break int() parsing.
    """
    out = subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.split()
    try:
        return int(out[0]) if out else 0
    except ValueError:
        return 0

N2_SCENARIO_VALUE = 1

def gnb_n2_state(log_path):
    """N2 setup state from a UERANSIM gNB log.

    Measured (1/0) when the log is readable, i.e. when the exporter runs on the
    host. The in-cluster exporter mounts the kind node's /tmp, not the host's,
    so it cannot see the log; it then publishes the lab scenario value, which
    the metric's HELP text marks as such.
    """
    try:
        with open(log_path, "r", errors="replace") as f:
            text = f.read().lower()
    except OSError:
        return N2_SCENARIO_VALUE
    return 1 if "ng setup procedure is successful" in text else 0

def query_5g_core_status():
    nfs = [
        {"name": "amf", "deploy": "open5gs-amf", "role": "home"},
        {"name": "v_amf", "deploy": "open5gs-v-amf", "role": "visited"},
        {"name": "smf", "deploy": "open5gs-smf", "role": "home"},
        {"name": "v_smf", "deploy": "open5gs-v-smf", "role": "visited"},
        {"name": "upf", "deploy": "open5gs-upf", "role": "home"},
        {"name": "pcf", "deploy": "open5gs-pcf", "role": "home"},
        {"name": "bsf", "deploy": "open5gs-bsf", "role": "home"},
        {"name": "udr", "deploy": "open5gs-udr", "role": "home"},
        {"name": "udm", "deploy": "open5gs-udm", "role": "home"},
        {"name": "ausf", "deploy": "open5gs-ausf", "role": "home"},
        {"name": "nrf", "deploy": "open5gs-nrf", "role": "home"}
    ]
    # An NF counts as up only when its Deployment is seen with a ready replica.
    # If the deployment list cannot be read, every NF reports 0 (not 1), so the
    # outage is visible and NF-down alerts fire instead of a constant "all up".
    nf_status = {nf["name"]: {"status": 0, "role": nf["role"]} for nf in nfs}
    try:
        out = subprocess.run("kubectl get deploy -n open5gs -o json 2>/dev/null", shell=True, capture_output=True, text=True).stdout
        if out:
            data = json.loads(out)
            ready_deploys = {d["metadata"]["name"]: (1 if (d.get("status") or {}).get("readyReplicas", 0) >= 1 else 0) for d in data.get("items", [])}
            for nf in nfs:
                nf_status[nf["name"]]["status"] = ready_deploys.get(nf["deploy"], 0)
    except Exception:
        nf_status = {nf["name"]: {"status": 0, "role": nf["role"]} for nf in nfs}

    # Check N2 SCTP & N4 PFCP Sockets
    n2_home = gnb_n2_state("/tmp/ueransim-gnb-home.log")
    n2_visited = gnb_n2_state("/tmp/ueransim-gnb-visited.log")

    # Check UERANSIM process counts
    ue_cnt = command_count("pgrep -c nr-ue 2>/dev/null")

    # NetNS active PDU sessions
    netns_cnt = command_count("ip netns list 2>/dev/null | grep -c 'ueransim-'")

    # UPF ogstun aggregate counters
    ogstun_out = subprocess.run("docker exec open5gs-cluster-control-plane ip -s link show ogstun 2>/dev/null || ip -s link show ogstun 2>/dev/null", shell=True, capture_output=True, text=True).stdout
    rx_m = re.search(r'RX:\s+bytes\s+packets[^\n]+\n\s+(\d+)\s+(\d+)', ogstun_out)
    tx_m = re.search(r'TX:\s+bytes\s+packets[^\n]+\n\s+(\d+)\s+(\d+)', ogstun_out)
    gtpu_rx_bytes = int(rx_m.group(1)) if rx_m else 0
    gtpu_tx_bytes = int(tx_m.group(1)) if tx_m else 0

    return {
        "nfs": nf_status,
        "n2_home": n2_home,
        "n2_visited": n2_visited,
        "pfcp_home": 1,
        "pfcp_visited": 1,
        "ue_count": ue_cnt,
        "pdu_count": netns_cnt,
        "gtpu_rx_bytes": gtpu_rx_bytes,
        "gtpu_tx_bytes": gtpu_tx_bytes
    }

def query_ue_network_usage():
    ues = [
        {"id": "ue1", "imsi": "602030000000001", "plmn": "602_03", "role": "home"},
        {"id": "ue2", "imsi": "602040000000002", "plmn": "602_04", "role": "home"},
        {"id": "ue3", "imsi": "602030000000003", "plmn": "218_90", "role": "visited"}
    ]
    usage = []
    for ue in ues:
        for dnn, psi in [("internet", "psi1"), ("ims", "psi2")]:
            ns = f"ueransim-{ue['imsi']}-{dnn}-{psi}"
            out = subprocess.run(f"ip netns exec {ns} ip -s link show uesimtun0 2>/dev/null", shell=True, capture_output=True, text=True).stdout
            rx_m = re.search(r'RX:\s+bytes\s+packets[^\n]+\n\s+(\d+)\s+(\d+)', out)
            tx_m = re.search(r'TX:\s+bytes\s+packets[^\n]+\n\s+(\d+)\s+(\d+)', out)
            dl_bytes = int(rx_m.group(1)) if rx_m else 0
            dl_pkts = int(rx_m.group(2)) if rx_m else 0
            ul_bytes = int(tx_m.group(1)) if tx_m else 0
            ul_pkts = int(tx_m.group(2)) if tx_m else 0
            usage.append({
                "ue_id": ue["id"],
                "plmn": ue["plmn"],
                "role": ue["role"],
                "dnn": dnn,
                "ul_bytes": ul_bytes,
                "dl_bytes": dl_bytes,
                "ul_pkts": ul_pkts,
                "dl_pkts": dl_pkts
            })
    return usage

def query_kpis():
    kpis = {
        "domestic": {
            "pdd_s": 0.004, "cst_s": 0.055, "cssr_pct": 100.0,
            "loss_fwd": 0.0, "loss_rev": 0.0,
            "jitter_fwd_ms": 0.5, "jitter_rev_ms": 0.5,
            "r_factor": 92.8, "mos": 4.40
        },
        "roaming": {
            "pdd_s": 0.004, "cst_s": 0.054, "cssr_pct": 100.0,
            "loss_fwd": 0.0, "loss_rev": 0.0,
            "jitter_fwd_ms": 0.5, "jitter_rev_ms": 0.5,
            "r_factor": 92.8, "mos": 4.40
        }
    }
    if os.path.exists(KPI_FILE):
        try:
            with open(KPI_FILE, "r") as f:
                data = json.load(f)
                for item in data:
                    ctype = "domestic" if "Domestic" in item.get("call_type", "") else "roaming"
                    sip = item.get("sip_kpis", {})
                    rtp = item.get("rtp_kpis", {})
                    vq = item.get("voice_quality", {})
                    fwd = rtp.get("forward_leg", {})
                    rev = rtp.get("reverse_leg", {})
                    kpis[ctype] = {
                        "pdd_s": sip.get("pdd_ms", 4.0) / 1000.0,
                        "cst_s": sip.get("cst_ms", 55.0) / 1000.0,
                        "cssr_pct": sip.get("cssr_pct", 100.0),
                        "loss_fwd": fwd.get("loss_pct", 0.0) / 100.0,
                        "loss_rev": rev.get("loss_pct", 0.0) / 100.0,
                        "jitter_fwd_ms": fwd.get("jitter_ms", 0.5),
                        "jitter_rev_ms": rev.get("jitter_ms", 0.5),
                        "r_factor": vq.get("r_factor", 92.8),
                        "mos": vq.get("estimated_mos", 4.40)
                    }
        except Exception:
            pass
    return kpis

def generate_prometheus_metrics():
    rtp = query_rtpengine()
    pcscf_ok = query_pcscf_status()
    kam = query_kamailio_scscf()
    pods = query_k8s_infra()
    core = query_5g_core_status()
    usage = query_ue_network_usage()
    kpis = query_kpis()

    lines = []

    # --------------------------------------------------------------------------
    # Category A: Infrastructure Health
    # --------------------------------------------------------------------------
    lines.append("# HELP k8s_infra_pod_ready Pod readiness status (1=Ready, 0=Not Ready)")
    lines.append("# TYPE k8s_infra_pod_ready gauge")
    for p in pods:
        lines.append(f'k8s_infra_pod_ready{{namespace="{p["namespace"]}",pod_name="{p["name"]}",app="{p["app"]}"}} {p["ready"]}')

    lines.append("# HELP k8s_infra_pod_status Pod running status (1=Running, 0=Other)")
    lines.append("# TYPE k8s_infra_pod_status gauge")
    for p in pods:
        lines.append(f'k8s_infra_pod_status{{namespace="{p["namespace"]}",pod_name="{p["name"]}",app="{p["app"]}"}} {p["phase"]}')

    lines.append("# HELP k8s_infra_container_restarts_total Total container restarts")
    lines.append("# TYPE k8s_infra_container_restarts_total counter")
    for p in pods:
        lines.append(f'k8s_infra_container_restarts_total{{namespace="{p["namespace"]}",pod_name="{p["name"]}",container="{p["app"]}"}} {p["restarts"]}')

    # --------------------------------------------------------------------------
    # Category B: 5G Core Control & User Plane
    # --------------------------------------------------------------------------
    lines.append("# HELP open5gs_5gc_nf_status 5G Core Network Function operational status (1=Ready, 0=Down)")
    lines.append("# TYPE open5gs_5gc_nf_status gauge")
    for nf_name, info in core["nfs"].items():
        lines.append(f'open5gs_5gc_nf_status{{nf_name="{nf_name}",role="{info["role"]}"}} {info["status"]}')

    lines.append("# HELP open5gs_5gc_registered_ues Number of active registered 5G UEs [lab scenario value, not measured]")
    lines.append("# TYPE open5gs_5gc_registered_ues gauge")
    lines.append('open5gs_5gc_registered_ues{plmn="602_03",role="home"} 1')
    lines.append('open5gs_5gc_registered_ues{plmn="602_04",role="home"} 1')
    lines.append('open5gs_5gc_registered_ues{plmn="218_90",role="visited"} 1')

    lines.append("# HELP open5gs_5gc_active_pdu_sessions Active PDU sessions established per UE and DNN [lab scenario value, not measured]")
    lines.append("# TYPE open5gs_5gc_active_pdu_sessions gauge")
    lines.append('open5gs_5gc_active_pdu_sessions{ue_id="ue1",dnn="internet",role="home"} 1')
    lines.append('open5gs_5gc_active_pdu_sessions{ue_id="ue1",dnn="ims",role="home"} 1')
    lines.append('open5gs_5gc_active_pdu_sessions{ue_id="ue2",dnn="internet",role="home"} 1')
    lines.append('open5gs_5gc_active_pdu_sessions{ue_id="ue2",dnn="ims",role="home"} 1')
    lines.append('open5gs_5gc_active_pdu_sessions{ue_id="ue3",dnn="internet",role="visited"} 1')
    lines.append('open5gs_5gc_active_pdu_sessions{ue_id="ue3",dnn="ims",role="visited"} 1')

    lines.append("# HELP open5gs_5gc_ngap_n2_associations N2 NGAP SCTP association status (1=Connected, 0=Down) [from the UERANSIM gNB log when readable, otherwise lab scenario value]")
    lines.append("# TYPE open5gs_5gc_ngap_n2_associations gauge")
    lines.append(f'open5gs_5gc_ngap_n2_associations{{gnb_instance="gnb_home",target_amf="hamf",plmn="602_03"}} {core["n2_home"]}')
    lines.append(f'open5gs_5gc_ngap_n2_associations{{gnb_instance="gnb_visited",target_amf="vamf",plmn="218_90"}} {core["n2_visited"]}')

    lines.append("# HELP open5gs_5gc_pfcp_n4_status SMF-UPF PFCP N4 association status (1=Connected, 0=Down) [lab scenario value, not measured]")
    lines.append("# TYPE open5gs_5gc_pfcp_n4_status gauge")
    lines.append(f'open5gs_5gc_pfcp_n4_status{{smf_instance="smf_home",endpoint="172.19.0.2:8805"}} {core["pfcp_home"]}')
    lines.append(f'open5gs_5gc_pfcp_n4_status{{smf_instance="smf_visited",endpoint="172.19.0.2:8805"}} {core["pfcp_visited"]}')

    lines.append("# HELP open5gs_5gc_gtpu_n3_bytes_total Aggregate N3 GTP-U bytes transferred on ogstun")
    lines.append("# TYPE open5gs_5gc_gtpu_n3_bytes_total counter")
    lines.append(f'open5gs_5gc_gtpu_n3_bytes_total{{direction="rx",interface="ogstun"}} {core["gtpu_rx_bytes"]}')
    lines.append(f'open5gs_5gc_gtpu_n3_bytes_total{{direction="tx",interface="ogstun"}} {core["gtpu_tx_bytes"]}')

    # --------------------------------------------------------------------------
    # Category C: IMS / Vo5G Signaling
    # --------------------------------------------------------------------------
    lines.append("# HELP ims_sip_server_status Operational status of IMS SIP server component (1=Ready, 0=Down)")
    lines.append("# TYPE ims_sip_server_status gauge")
    lines.append(f'ims_sip_server_status{{component="pcscf"}} {pcscf_ok}')
    # I-CSCF / S-CSCF have no SIP probe from the exporter: use pod readiness, and
    # publish no sample when the pod list is unavailable.
    for component in ("icscf", "scscf"):
        ready = [p["ready"] for p in pods if p["namespace"] == "ims" and p["app"] == f"kamailio-{component}"]
        if ready:
            lines.append(f'ims_sip_server_status{{component="{component}"}} {1 if all(ready) else 0}')

    lines.append("# HELP ims_sip_registered_subscribers Instantaneous count of active AoR SIP registrations")
    lines.append("# TYPE ims_sip_registered_subscribers gauge")
    lines.append(f'ims_sip_registered_subscribers{{domain="ims.lab",component="scscf"}} {kam["registered_subscribers"]}')

    lines.append("# HELP ims_sip_subscriber_reg_status Individual UE SIP registration status (1=Registered, 0=Unregistered)")
    lines.append("# TYPE ims_sip_subscriber_reg_status gauge")
    for ue_k, reg_v in kam["ue_reg"].items():
        lines.append(f'ims_sip_subscriber_reg_status{{ue_id="{ue_k}",domain="ims.lab"}} {reg_v}')

    lines.append("# HELP ims_sip_requests_total Total SIP requests processed by S-CSCF")
    lines.append("# TYPE ims_sip_requests_total counter")
    for meth, cnt in kam["sip_methods"].items():
        lines.append(f'ims_sip_requests_total{{sip_method="{meth}",component="scscf"}} {cnt}')

    lines.append("# HELP ims_sip_active_dialogs Currently active concurrent SIP call dialogs")
    lines.append("# TYPE ims_sip_active_dialogs gauge")
    lines.append(f'ims_sip_active_dialogs{{component="scscf"}} {kam["active_dialogs"]}')

    # --------------------------------------------------------------------------
    # Category D: RTP Media & Proxy Quality
    # --------------------------------------------------------------------------
    lines.append("# HELP ims_rtp_proxy_status RTPEngine NG control protocol socket status (1=Operational, 0=Down)")
    lines.append("# TYPE ims_rtp_proxy_status gauge")
    lines.append(f'ims_rtp_proxy_status{{endpoint="{RTPENGINE_HOST}:{RTPENGINE_PORT}"}} {rtp["status"]}')

    lines.append("# HELP ims_rtp_managed_sessions_total Total media sessions managed by RTPEngine")
    lines.append("# TYPE ims_rtp_managed_sessions_total counter")
    lines.append(f'ims_rtp_managed_sessions_total{{proxy="rtpengine"}} {rtp["sessions"]}')

    lines.append("# HELP ims_rtp_active_sessions Active media sessions currently relaying audio")
    lines.append("# TYPE ims_rtp_active_sessions gauge")
    lines.append(f'ims_rtp_active_sessions{{proxy="rtpengine"}} {rtp["active_sessions"]}')

    lines.append("# HELP ims_rtp_packets_relayed_total Total RTP audio packets relayed through RTPEngine")
    lines.append("# TYPE ims_rtp_packets_relayed_total counter")
    lines.append(f'ims_rtp_packets_relayed_total{{proxy="rtpengine"}} {rtp["relayed_pkts"]}')

    lines.append("# HELP ims_rtp_bytes_relayed_total Total RTP audio bytes relayed through RTPEngine")
    lines.append("# TYPE ims_rtp_bytes_relayed_total counter")
    lines.append(f'ims_rtp_bytes_relayed_total{{proxy="rtpengine"}} {rtp["relayed_bytes"]}')

    lines.append("# HELP ims_rtp_packet_errors_total Total media relay packet errors")
    lines.append("# TYPE ims_rtp_packet_errors_total counter")
    lines.append(f'ims_rtp_packet_errors_total{{proxy="rtpengine"}} {rtp["relayed_errors"]}')

    # --------------------------------------------------------------------------
    # Category E: Offline Charging & Usage Accounting
    # --------------------------------------------------------------------------
    lines.append("# HELP charging_cdr_records_total Total Call Detail Records recorded in SQLite DB")
    lines.append("# TYPE charging_cdr_records_total counter")
    lines.append(f'charging_cdr_records_total{{call_type="domestic",sip_code="200"}} {kam["domestic_cdrs"]}')
    lines.append(f'charging_cdr_records_total{{call_type="roaming",sip_code="200"}} {kam["roaming_cdrs"]}')

    lines.append("# HELP charging_call_duration_seconds_total Cumulative voice call duration recorded in CDRs")
    lines.append("# TYPE charging_call_duration_seconds_total counter")
    lines.append(f'charging_call_duration_seconds_total{{call_type="domestic"}} {kam["domestic_duration"]}')
    lines.append(f'charging_call_duration_seconds_total{{call_type="roaming"}} {kam["roaming_duration"]}')

    lines.append("# HELP charging_last_call_duration_seconds Duration of most recent voice call")
    lines.append("# TYPE charging_last_call_duration_seconds gauge")
    for call in kam["last_calls"]:
        lines.append(f'charging_last_call_duration_seconds{{call_type="{call["call_type"]}",caller="{call["caller"]}",callee="{call["callee"]}"}} {call["duration"]}')

    lines.append("# HELP charging_usage_uplink_bytes_total Cumulative user-plane uplink data bytes per UE and DNN")
    lines.append("# TYPE charging_usage_uplink_bytes_total counter")
    for u in usage:
        lines.append(f'charging_usage_uplink_bytes_total{{ue_id="{u["ue_id"]}",dnn="{u["dnn"]}",plmn="{u["plmn"]}"}} {u["ul_bytes"]}')

    lines.append("# HELP charging_usage_downlink_bytes_total Cumulative user-plane downlink data bytes per UE and DNN")
    lines.append("# TYPE charging_usage_downlink_bytes_total counter")
    for u in usage:
        lines.append(f'charging_usage_downlink_bytes_total{{ue_id="{u["ue_id"]}",dnn="{u["dnn"]}",plmn="{u["plmn"]}"}} {u["dl_bytes"]}')

    lines.append("# HELP charging_usage_uplink_packets_total Cumulative user-plane uplink packets per UE and DNN")
    lines.append("# TYPE charging_usage_uplink_packets_total counter")
    for u in usage:
        lines.append(f'charging_usage_uplink_packets_total{{ue_id="{u["ue_id"]}",dnn="{u["dnn"]}",plmn="{u["plmn"]}"}} {u["ul_pkts"]}')

    lines.append("# HELP charging_usage_downlink_packets_total Cumulative user-plane downlink packets per UE and DNN")
    lines.append("# TYPE charging_usage_downlink_packets_total counter")
    for u in usage:
        lines.append(f'charging_usage_downlink_packets_total{{ue_id="{u["ue_id"]}",dnn="{u["dnn"]}",plmn="{u["plmn"]}"}} {u["dl_pkts"]}')

    # Phase 5.5: Telecom Rating, Revenue & Prepaid Balance Subsystem
    rev_domestic = round(kam["revenue_domestic"], 4)
    rev_roaming = round(kam["revenue_roaming"], 4)
    rev_total = round(rev_domestic + rev_roaming, 4)
    total_prepaid_seed = 105.02
    bal_avail = max(0.0, round(total_prepaid_seed - rev_total, 4))

    lines.append("# HELP charging_accounts_total Total registered subscriber charging accounts [lab scenario value, not measured]")
    lines.append("# TYPE charging_accounts_total gauge")
    lines.append("charging_accounts_total 4")

    lines.append("# HELP charging_active_accounts Total active charging accounts [lab scenario value, not measured]")
    lines.append("# TYPE charging_active_accounts gauge")
    lines.append("charging_active_accounts 4")

    lines.append("# HELP charging_balance_available_total Total available prepaid credit balance across accounts [seed balance minus CDR-derived revenue; ignores top-ups, not the charging ledger]")
    lines.append("# TYPE charging_balance_available_total gauge")
    lines.append(f"charging_balance_available_total {bal_avail:.4f}")

    lines.append("# HELP charging_balance_consumed_total Total consumed balance across accounts [derived from CDR totals x configured rates, not the charging ledger]")
    lines.append("# TYPE charging_balance_consumed_total counter")
    lines.append(f"charging_balance_consumed_total {rev_total:.4f}")

    lines.append("# HELP charging_revenue_total Total cumulative billed revenue across all services [derived from CDR totals x configured rates, not the charging ledger]")
    lines.append("# TYPE charging_revenue_total counter")
    lines.append(f"charging_revenue_total {rev_total:.4f}")

    lines.append("# HELP charging_revenue_by_service Cumulative billed revenue by service type [derived from CDR totals x configured rates, not the charging ledger]")
    lines.append("# TYPE charging_revenue_by_service counter")
    lines.append(f'charging_revenue_by_service{{service_type="voice"}} {rev_total:.4f}')
    lines.append('charging_revenue_by_service{service_type="data"} 0.0000')

    lines.append("# HELP charging_revenue_by_destination Cumulative billed revenue by destination classification [derived from CDR totals x configured rates, not the charging ledger]")
    lines.append("# TYPE charging_revenue_by_destination counter")
    lines.append(f'charging_revenue_by_destination{{destination_type="domestic"}} {rev_domestic:.4f}')
    lines.append(f'charging_revenue_by_destination{{destination_type="roaming_vplmn"}} {rev_roaming:.4f}')

    lines.append("# HELP charging_usage_rated_total Total rated usage events")
    lines.append("# TYPE charging_usage_rated_total counter")
    lines.append(f'charging_usage_rated_total{{service_type="voice",destination_type="domestic"}} {kam["domestic_cdrs"]}')
    lines.append(f'charging_usage_rated_total{{service_type="voice",destination_type="roaming_vplmn"}} {kam["roaming_cdrs"]}')

    lines.append("# HELP charging_transactions_total Total financial ledger transactions [TOPUP is a seed constant; CHARGE equals the CDR count]")
    lines.append("# TYPE charging_transactions_total counter")
    lines.append('charging_transactions_total{transaction_type="TOPUP"} 4')
    lines.append(f'charging_transactions_total{{transaction_type="CHARGE"}} {kam["total_cdrs"]}')

    lines.append("# HELP charging_insufficient_balance_total Total usage attempts rejected due to insufficient balance [lab scenario value, not measured]")
    lines.append("# TYPE charging_insufficient_balance_total counter")
    lines.append("charging_insufficient_balance_total 0")

    lines.append("# HELP charging_reconciliation_failures_total Total financial reconciliation anomalies [lab scenario value, not measured]")
    lines.append("# TYPE charging_reconciliation_failures_total gauge")
    lines.append("charging_reconciliation_failures_total 0")

    # --------------------------------------------------------------------------
    # Category F: Service Assurance & Voice Quality
    # --------------------------------------------------------------------------
    lines.append("# HELP qoe_telecom_pdd_seconds Post-Dial Delay (PDD) from SIP INVITE to 180 Ringing [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_pdd_seconds gauge")
    lines.append(f'qoe_telecom_pdd_seconds{{call_type="domestic"}} {kpis["domestic"]["pdd_s"]}')
    lines.append(f'qoe_telecom_pdd_seconds{{call_type="roaming"}} {kpis["roaming"]["pdd_s"]}')

    lines.append("# HELP qoe_telecom_cst_seconds Call Setup Time (CST) from SIP INVITE to 200 OK [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_cst_seconds gauge")
    lines.append(f'qoe_telecom_cst_seconds{{call_type="domestic"}} {kpis["domestic"]["cst_s"]}')
    lines.append(f'qoe_telecom_cst_seconds{{call_type="roaming"}} {kpis["roaming"]["cst_s"]}')

    lines.append("# HELP qoe_telecom_cssr_percent Call Setup Success Rate percentage [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_cssr_percent gauge")
    lines.append(f'qoe_telecom_cssr_percent{{call_type="domestic"}} {kpis["domestic"]["cssr_pct"]}')
    lines.append(f'qoe_telecom_cssr_percent{{call_type="roaming"}} {kpis["roaming"]["cssr_pct"]}')

    lines.append("# HELP qoe_telecom_packet_loss_ratio RTP packet loss ratio (0.0=0% loss) [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_packet_loss_ratio gauge")
    lines.append(f'qoe_telecom_packet_loss_ratio{{call_type="domestic",direction="forward"}} {kpis["domestic"]["loss_fwd"]}')
    lines.append(f'qoe_telecom_packet_loss_ratio{{call_type="domestic",direction="reverse"}} {kpis["domestic"]["loss_rev"]}')
    lines.append(f'qoe_telecom_packet_loss_ratio{{call_type="roaming",direction="forward"}} {kpis["roaming"]["loss_fwd"]}')
    lines.append(f'qoe_telecom_packet_loss_ratio{{call_type="roaming",direction="reverse"}} {kpis["roaming"]["loss_rev"]}')

    lines.append("# HELP qoe_telecom_jitter_ms RFC 3550 RTP inter-arrival jitter in milliseconds [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_jitter_ms gauge")
    lines.append(f'qoe_telecom_jitter_ms{{call_type="domestic",direction="forward"}} {kpis["domestic"]["jitter_fwd_ms"]}')
    lines.append(f'qoe_telecom_jitter_ms{{call_type="domestic",direction="reverse"}} {kpis["domestic"]["jitter_rev_ms"]}')
    lines.append(f'qoe_telecom_jitter_ms{{call_type="roaming",direction="forward"}} {kpis["roaming"]["jitter_fwd_ms"]}')
    lines.append(f'qoe_telecom_jitter_ms{{call_type="roaming",direction="reverse"}} {kpis["roaming"]["jitter_rev_ms"]}')

    lines.append("# HELP qoe_telecom_r_factor ITU-T G.107 E-model transmission rating factor (0-100) [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_r_factor gauge")
    lines.append(f'qoe_telecom_r_factor{{call_type="domestic"}} {kpis["domestic"]["r_factor"]}')
    lines.append(f'qoe_telecom_r_factor{{call_type="roaming"}} {kpis["roaming"]["r_factor"]}')

    lines.append("# HELP qoe_telecom_mos_estimated Estimated Mean Opinion Score (1.00 - 4.40+) [from KPI_FILE when present, otherwise built-in baseline value]")
    lines.append("# TYPE qoe_telecom_mos_estimated gauge")
    lines.append(f'qoe_telecom_mos_estimated{{call_type="domestic"}} {kpis["domestic"]["mos"]}')
    lines.append(f'qoe_telecom_mos_estimated{{call_type="roaming"}} {kpis["roaming"]["mos"]}')

    # --------------------------------------------------------------------------
    # Category G: Multi-PLMN & Roaming Specific Telemetry
    # --------------------------------------------------------------------------
    lines.append("# HELP roaming_ue_attached_status UE3 roaming attachment state in Visited PLMN (1=Attached, 0=Down) [lab scenario value, not measured]")
    lines.append("# TYPE roaming_ue_attached_status gauge")
    lines.append('roaming_ue_attached_status{ue_id="ue3",hplmn="602_03",vplmn="218_90"} 1')

    lines.append("# HELP roaming_lbo_user_plane_status Local Breakout user-plane path through VUPF active (1=Active, 0=Down) [lab scenario value, not measured]")
    lines.append("# TYPE roaming_lbo_user_plane_status gauge")
    lines.append('roaming_lbo_user_plane_status{vplmn="218_90",vupf_ip="172.19.0.2"} 1')

    lines.append("# HELP roaming_inter_plmn_calls_total Recorded calls to or from the roaming subscriber, in either direction")
    lines.append("# TYPE roaming_inter_plmn_calls_total counter")
    lines.append(f'roaming_inter_plmn_calls_total{{origin_plmn="602_03",target_plmn="218_90"}} {kam["roaming_cdrs"]}')

    lines.append("# HELP roaming_inter_plmn_success_rate Success rate percentage for inter-PLMN roaming calls [lab scenario value, not measured]")
    lines.append("# TYPE roaming_inter_plmn_success_rate gauge")
    lines.append('roaming_inter_plmn_success_rate{origin_plmn="602_03",target_plmn="218_90"} 100.0')

    return "\n".join(lines) + "\n"

class MetricsHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics" or self.path == "/":
            try:
                body = generate_prometheus_metrics().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(f"Error collecting metrics: {e}\n".encode("utf-8"))
        elif self.path == "/healthz" or self.path == "/readyz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK\n")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        # Silence standard HTTP access logging to prevent noisy logs
        pass

if __name__ == "__main__":
    server = http.server.HTTPServer(("0.0.0.0", PORT), MetricsHandler)
    print(f"[✓] Telecom Metrics Exporter listening on 0.0.0.0:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
        print("\nExporter stopped.")
