# Kamailio IMS Service Layer for 5G SA Lab

This directory contains the Kubernetes manifests and configurations to deploy a software-based 3GPP IMS (IP Multimedia Subsystem) service layer on top of Open5GS 5G Standalone core.

---

## 🏛️ Architecture Overview

```text
                          5G SA User Plane (GTP-U / N3)
                                       │
                                       ▼
                  UPF (ogstun on kind node, IP: 10.46.0.1)
                                       │
                  ┌────────────────────┴────────────────────┐
                  │                                         │
       [UE1: 10.46.0.x:5060]                     [UE2: 10.46.0.y:5060]
       IMSI: 602030000000001 (602/03)            IMSI: 602040000000002 (602/04)
       SIP: sip:ue1@ims.lab                      SIP: sip:ue2@ims.lab
                  │                                         │
                  └────────────────────┬────────────────────┘
                                       │ SIP Signaling
                                       ▼
    ┌─────────────────────────────────────────────────────────────────────────┐
    │ Kubernetes Namespace: ims                                               │
    │                                                                         │
    │  ┌───────────────────────────────────────────────────────────────────┐  │
    │  │ P-CSCF (Proxy-CSCF) — kamailio-pcscf                              │  │
    │  │ • Listener: 10.46.0.1:5060 (hostNetwork: true)                    │  │
    │  │ • Path Header Insertion (RFC 3327)                                │  │
    │  │ • Outbound / Inbound Proxy for 5G UE Subnet 10.46.0.0/16          │  │
    │  └──────────────────┬─────────────────────────────▲──────────────────┘  │
    │                     │                             │                     │
    │                     ▼                             │                     │
    │  ┌────────────────────────────────────┐           │                     │
    │  │ I-CSCF (Interrogating-CSCF)        │           │ Terminating Leg     │
    │  │ • kamailio-icscf:5060              │           │                     │
    │  │ • Ingress Router for Home Network  │           │                     │
    │  └──────────────────┬─────────────────┘           │                     │
    │                     │                             │                     │
    │                     ▼                             │                     │
    │  ┌────────────────────────────────────────────────┴──────────────────┐  │
    │  │ S-CSCF (Serving-CSCF) — kamailio-scscf                            │  │
    │  │ • kamailio-scscf:5060                                             │  │
    │  │ • User Registration (usrloc) & SQLite Subscriber Auth (auth_db)   │  │
    │  │ • SIP Routing (Originating & Terminating Session Legs)            │  │
    │  └───────────────────────────────────────────────────────────────────┘  │
    │                                                                         │
    │  ┌───────────────────────────────────────────────────────────────────┐  │
    │  │ RTPEngine (Media Relay Daemon) — rtpengine                        │  │
    │  │ • Control: 127.0.0.1:22222 (UDP NG protocol, node loopback only)  │  │
    │  │ • Media Relay Port Range: UDP 20000-20100                         │  │
    │  └───────────────────────────────────────────────────────────────────┘  │
    └─────────────────────────────────────────────────────────────────────────┘
```

---

## 📁 Manifest Files

| File | Type | Description |
| :--- | :--- | :--- |
| `namespace.yaml` | `Namespace` | Creates isolated `ims` namespace |
| `configmap.yaml` | `ConfigMap` | Kamailio configuration files (`pcscf.cfg`, `icscf.cfg`, `scscf.cfg`) and SQLite DB init |
| `Dockerfile` | Image | `ims-node`, used by all IMS pods and the telecom exporter |
| `rtpengine.yaml` | `Deployment` | Media proxy for SDP rewriting and bidirectional RTP relay (`hostNetwork: true`) |
| `scscf.yaml` | `Deployment`, `Service` | Serving-CSCF with SQLite subscriber backend (Digest MD5) |
| `icscf.yaml` | `Deployment`, `Service` | Interrogating-CSCF for domain routing |
| `pcscf.yaml` | `Deployment`, `Service` | Proxy-CSCF binding to hostNetwork `10.46.0.1:5060` |

---

## 👥 Provisioned IMS Subscribers

| Subscriber | IMSI | IMPU (SIP URI) | IMPI (Auth User) | Password | IMS IP Allocation |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **UE1** | `602030000000001` (PLMN `602/03`) | `sip:ue1@ims.lab` | `ue1` | `password123` | Dynamic (`10.46.0.0/16`) |
| **UE2** | `602040000000002` (PLMN `602/04`) | `sip:ue2@ims.lab` | `ue2` | `password123` | Dynamic (`10.46.0.0/16`) |

---

## 🚀 Deployment & Operation

### 1. Deploy the IMS Stack
```bash
# The image, once:
sudo podman build -t ims-node:latest k8s/ims
# The IMS is deployed with the rest of the lab. Do not apply the manifests by hand:
# start-lab.sh fills in the config hash that restarts pods after a change.
bash scripts/start-lab.sh
```

### 2. Check Status of IMS Pods
```bash
kubectl -n ims get pods -o wide
```

### 3. Run Standalone IMS Diagnostics
```bash
sudo bash scripts/validate-ims-call.sh
```

### 4. Test End-to-End SIP Call & Bidirectional RTP Stream
```bash
sudo bash scripts/test-ims-call.sh
```

### 5. Run Full Regression Verification
```bash
sudo bash scripts/verify-lab.sh
```
