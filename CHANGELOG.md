# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- Subscribers can no longer reach the core. The UPF drops their traffic to pods, services, the node and the host before its NAT; only SIP, RTP, ping and the internet are left. NetworkPolicies limit the traffic between pods. `scripts/verify-isolation.sh` checks both on the running lab.
- MongoDB requires a login, with passwords generated into a Kubernetes Secret. `start-lab.sh` migrates existing data; see "MongoDB authentication" in `docs/OPERATIONS.md`.
- The RTPEngine control port listens on the loopback address of the node only, and its Service is gone.
- Grafana: random admin password from a Secret instead of `admin`, anonymous role `Viewer` instead of `Admin`. AMFs no longer offer NEA0/NIA0. New clusters do not publish PFCP and bind N2 to loopback. The exporter uses its own service account (exec limited to the `ims` namespace) instead of the cluster `admin.conf`, without `hostPID`.
- IMS: the P-CSCF rejects requests whose From identity did not register from that UE address, and the S-CSCF routes every leg through the P-CSCF, closing caller spoofing and P-CSCF bypass. UEs must re-register after a P-CSCF restart.
- S-CSCF: SIP header values are escaped for SQLite (doubled quotes) in the CDR `INSERT`; a crafted Call-ID or From-tag could forge CDRs or copy a subscriber's SIP password into one. CDR text is also no longer pasted into Python source run as root (`collect-charging-records.sh`), into GUI HTML, or unescaped into exporter labels.
- Prometheus no longer runs with `--web.enable-lifecycle` (unauthenticated `/-/quit` and `/-/reload`); restart the deployment after changing its configuration.
- Control Center: call and KPI actions no longer build root shell commands from request fields (unauthenticated command injection) and no longer embed a sudo password. Commands run as fixed argument vectors via `sudo -n`, a sudoers rule, or `ALLO_SUDO_PASSWORD`.
- Control Center listens on `127.0.0.1` by default (`GUI_HOST` overrides) and no longer sends wildcard CORS headers.
- Control Center: state-changing POSTs require a per-process CSRF token (`X-CSRF-Token`, served to the page and by `GET /api/csrf-token`), a same-origin `Origin`/`Referer`/`Sec-Fetch-Site` and a JSON body; every request requires an allowed `Host` (DNS rebinding); pages cannot be framed. A non-loopback `GUI_HOST` is refused unless `GUI_ALLOW_REMOTE=1`.
- Charging API (Erlang and Python fallback): listens on `127.0.0.1` by default instead of all interfaces; a non-loopback `CHARGING_HOST` requires `CHARGING_ALLOW_REMOTE=1`. Cross-site browser requests (`Origin`, `Sec-Fetch-Site`), unknown `Host` headers and non-JSON bodies are rejected, so a web page can no longer credit accounts or call `/v1/fault/simulate`. The Python fallback no longer sends `Access-Control-Allow-Origin: *`.

### Changed
- Roaming billing: a call is billed per leg. A home caller now pays the domestic rate even when the recipient roams, and the roaming recipient pays its own incoming leg. Before, Erlang charged only UE3 and Python charged the caller the roaming rate. Rules in `docs/charging/charging-rules.md`; `tests/charging-cases.json` runs against both engines. Calls already rated are not billed again.
- `test-ims-call.sh` fails when either side received less than 95 % of the RTP packets sent; before, a call without any audio passed. `verify-lab.sh` and `validate-ims-call.sh` report the measured packets instead of a fixed "25/25 (0% loss)".
- `measure-kpis.sh` dials each call type three times, computes the call success rate from the results (it was fixed at 100 %) and exits `1` when a KPI fails.
- QoE metrics, including MOS, have no data unless they were measured in the last hour; the exporter used to publish 4.40. The GUI shows "No data". `measure-kpis.sh` now delivers its result to the in-cluster exporter.
- Alerting: 11 rules that could never fire are removed, `RoamingUeDetached` uses a measured value, and `Open5gsNfDown` is new. 16 rules remain; see `docs/observability/alerting.md`.
- Charging API: `consume` and `refund` on a closed reservation return `409`, and data events require a `dnn`.

### Fixed
- Charging: reserve + event + consume billed one session twice; the Python reconciliation did not notice. An unknown caller's call was charged to the recipient. `consume`/`refund` accepted another account. Inactive accounts were charged. Reservations never expired. A numeric top-up `reference_id` was credited on every retry (Erlang). Zero-second calls cost 0.07 (Erlang).
- Charging: the Python API rejected every data event, and UE3 had no tariff for the IMS bearer (`tariff-premium-roaming-data-ims`, zero-rated like the others).
- Charging: with the Python service, `rate-cdrs` billed calls again that the call script had already reported. A roaming leg charged under the plain Call-ID by an older version could be billed again through reserve and consume. The two engines differed by 0.0001 on some data charges and treated empty, `null` and odd numeric fields differently.
- S-CSCF: the CDR stores one identity per subscriber. A caller could dial a recipient under another spelling, and the call was then not billed correctly. An answered call shorter than a second is recorded as 1 s instead of 0 (unanswered).
- `test-ims-call.sh` ignored charging errors, and did not report an answered call whose BYE got no reply.
- `verify-lab.sh` and `verify-rating.sh`: the N2, N3, N4, CDR and rating checks could pass without checking anything. They now look at the running functions and at the CDRs of the calls made in the same run.
- S-CSCF: a changed SIP password was reset to the default at every restart. A repeated BYE wrote a second CDR, and a BYE of an unknown dialog (after an S-CSCF restart) wrote one with a duration counted from 1970.
- Control Center: hanging up always reported success; it now reports the result of the call script. The Type column of the revenue table was empty, the search used field names that the API does not return, a call showed only the caller's charge, and a JSON body that is not an object closed the connection or started a default call (now `400`).
- `run-ue.sh` replaced the DNS settings of every network namespace on the host, and both run scripts looked for UERANSIM in another person's home directory.
- Pods kept running with their old configuration after a ConfigMap change; `start-lab.sh` now restarts those that use it.
- The Call-IDs of the call scripts repeated (after 28 hours, or 100 seconds in `measure-kpis.sh`), and a call with a known Call-ID is not billed again.
- `test-ims-call.sh` and `measure-kpis.sh` could decide that running UEs were missing (`grep -q` with `pipefail`) and restart all of them.
- Exporter: calls to UE1 were missing from the call and revenue totals, and UE3 calls were priced with the standard roaming rate.
- Charging accuracy: CDR duration starts at answer instead of at INVITE; calls are keyed by Call-ID, caller and start time instead of a row id that restarts (already rated calls are recognised and not charged again); data usage is charged for new bytes on every run instead of once ever; the Erlang ledger survives restarts.
- Erlang charging: the HTTP listener stayed open when the service stopped, and a restart could fail because its own port was still in use.
- Erlang charging: malformed requests (replayed Call-ID with an unknown account, string/array units, non-binary caller/callee) crashed `charging_server`, and the supervisor restart re-seeded every balance. Inputs are validated and unexpected exceptions are answered with `internal_error` while the ledger is kept.
- Erlang charging: a non-numeric `actual_charge` was treated as 0 (full refund); a missing `duration` was charged as 10 s; negative durations were billed. All are rejected now.
- Python charging: concurrent requests lost balance updates and charged one usage event several times. Balance mutations run in `BEGIN IMMEDIATE` transactions.
- Python charging: `Infinity`/`NaN` top-ups were accepted, over-consumption beyond available funds recorded uncollected revenue, the refund endpoint called a non-existent method, top-up `reference_id` was ignored, and `/health` claimed to be the Erlang service.
- Control Center: reconciliation FAIL (HTTP 500 from the Erlang API) was shown as UNKNOWN with 0 anomalies; offline sources were replaced by fabricated values (MOS 4.41, NFs UP, 3 subscribers online). Unavailable values are now null / UNKNOWN.
- Control Center: the Rate Quote Calculator referenced non-existent element IDs and never sent a request; data quotes now convert MB to bytes and pass the `internet` DNN.
- Exporter: the deployed ConfigMap ran an older copy that reported every NF as up, 3 registrations and all UEs as registered when none were, the P-CSCF as up when its probe failed, and RTPEngine bytes as GTP-U; it now embeds `scripts/telecom-exporter.py` (checked by tests). When Open5GS deployments cannot be listed every NF reports `0` instead of `1`. N2 is read from the gNB log when visible and otherwise published as the documented scenario value. Fixed a crash when no UE process is visible and invalid exposition lines (`{{component="icscf"}}`) that made Prometheus reject the scrape.
- Control Center: the overview is `OPERATIONAL` only when the charging service and every reported 5GC NF are up; per-call RTP packet/loss figures and topology NF states are no longer invented; the reconciliation toast reports the real anomaly count.
- `ChargingUnratedUsageHigh` alert used an invalid one-to-one `on()` match.

### Removed
- `package.json` and `package-lock.json`: the GUI is plain JavaScript and never used the React packages in them.

### Added
- Persistent volumes for MongoDB and the S-CSCF CDR database. `start-lab.sh` refuses to migrate an existing cluster until a backup is confirmed, and no longer rewrites existing subscribers. `scripts/backup-stopped-node.sh` backs up a stopped kind node.
- `scripts/backup-lab.sh`: back up MongoDB, S-CSCF CDRs and the Python charging database, verify a backup, and re-insert missing subscribers without changing existing ones.
- `k8s/ims/Dockerfile` for the `ims-node` image, which existed only as a snippet in the README.
- GitHub Actions workflow for the offline tests.
- `tests/` Python unittest suite and the `charging_robustness_tests` / `charging_security_tests` EUnit modules.
- `scripts/sync-exporter-configmap.py` to regenerate or check the exporter ConfigMap.

## [2.6.0] — 2026-08-16 (Phase 5.6)

### Added
- **Erlang/OTP Telecom Revenue & Charging Service (`services/charging-erlang/`)**:
  - Production-grade OTP application (`charging_service`) with `one_for_one` root supervisor (`charging_service_sup`).
  - Core charging `gen_server` (`charging_server`) with state management, balance buckets, reservations, and auditable transaction logging.
  - Deterministic rating calculation module (`charging_rating`) with 100% mathematical parity to the Phase 5.5 reference.
  - Multi-point financial reconciliation module (`charging_reconcile`) verifying account equity, cash aggregate equality, and idempotency.
  - High-performance Cowboy HTTP REST API on port `8085` (`/health`, `/metrics`, `/v1/accounts`, `/v1/rating/quote`, `/v1/charging/reserve`, `/v1/charging/consume`, `/v1/charging/refund`, `/v1/reconciliation`).
  - Fault-tolerance and supervision recovery endpoints (`/v1/fault/simulate`).
  - Dedicated EUnit test suite (`rebar3 eunit` — 25/25 PASS).
  - Automated end-to-end verification harness (`scripts/verify-erlang-charging.sh` — 22/22 PASS).
  - Consolidated regression test baseline expanded to **192 / 192 Tests Passing (100% Green)**.

## [2.5.0] — 2026-08-16 (Phase 5.5)

### Added
- **Telecom Rating Engine Subsystem (`src/charging/`)**:
  - Deterministic, explainable rating engine for voice and data usage events.
  - Multi-PLMN domestic vs. roaming tariff classification (`domestic` vs `roaming_vplmn`).
  - Declarative configuration files: `configs/charging/rate-plans.yaml`, `configs/charging/tariffs.yaml`, `configs/charging/accounts.yaml`.
  - Configurable setup fees, duration rates, minimum billable units, and ceiling rounding (`CEIL`).
  - Zero-rated policy for Vo5G IMS signaling bearer (`dnn: ims`).
- **Prepaid Balance Manager & Transaction Journal**:
  - Three-bucket balance architecture (`balance_available`, `balance_reserved`, `balance_consumed`).
  - Session reservation lifecycle (`RESERVE` hold $\rightarrow$ `CONSUME` with refund $\rightarrow$ `RELEASE`).
  - Strict non-negative balance enforcement with automated rejection on insufficient funds.
  - ACID SQLite database (`data/charging.sqlite`) with WAL mode and foreign key constraints.
  - Immutable audit ledger (`charging_transactions`) tracking all credit and debit operations.
- **Financial Reconciliation Engine (`src/charging/reconciliation.py`)**:
  - Mathematical integrity audit proving $\sum \text{Ledger} \equiv \text{Available} + \text{Reserved}$.
  - Idempotent rating protection rejecting duplicate CDR ingestion without double-charging.
- **CLI Management Utility (`scripts/rating-engine.py`)**:
  - Rich operator subcommands: `init-db`, `rate-cdrs`, `rate-data`, `balance`, `top-up`, `history`, `reconcile`, `report`, `simulate-call`.
- **Full-Stack Observability & Incident Detection Integration**:
  - Extended `telecom-exporter` (`:9100`) with 12 Phase 5.5 metrics (`charging_revenue_total`, `charging_balance_available_total`, etc.).
  - Added **Section J: Telecom Rating, Prepaid Balance & Revenue Management** to Grafana Dashboard (`:30300`), expanding total dashboard panels to 53.
  - Added 5 declarative charging alert rules to Alertmanager (`telecom_rating_charging_alerts`).
- **Automated Verification Suite (`scripts/verify-rating.sh`)**:
  - 22 deterministic automated tests covering CLI, schema, rating, balance lifecycle, idempotency, reconciliation, and observability.
  - Total repository regression test count expanded to **169 / 169 Tests Passing (100% Green)**.

### Clarifications & Scope
- **Laboratory-Grade Offline Rating**: Designed for revenue engineering and tariff experimentation using SQLite CDRs; distinct from a 3GPP Rel-16 production online Charging Function (CHF / `Nchf`).

---

## [2.0.0] — 2026-08-15

### Added
- **Kamailio IMS Service Layer**:
  - P-CSCF with `hostNetwork` ingress (`10.46.0.1:5060`) and RFC 3327 Path routing.
  - I-CSCF with ClusterIP service and domain routing for `ims.lab`.
  - S-CSCF with memory-backed usrloc registrar and SQLite Digest MD5 authentication.
- **RTPEngine Media Proxy**:
  - SDP offer/answer endpoint rewriting to `10.46.0.1` and dynamic media relay ports (`20000-20100`).
  - NG protocol control over UDP port `22222`.
  - Automatic media session deletion upon BYE dialog teardown.
- **Multi-UE 5G SA & Multi-PLMN Support**:
  - Parallel multi-PLMN UE instances (`602030000000001` [PLMN 602/03] and `602040000000002` [PLMN 602/04]) with independent network namespaces.
  - Shared gNodeB multi-PLMN SIB1 broadcast and NGAP setup.
  - Concurrent dual PDU sessions (`internet` and `ims` DNNs).
  - Dynamic SMF IP address resolution across `10.45.0.0/16` and `10.46.0.0/16`.
- **Automated Verification Suite**:
  - `scripts/validate-ims-call.sh` (22/22 standalone IMS checks passed).
  - `scripts/test-ims-call.sh` (end-to-end SIP call & 25/25 bidirectional G.711 PCMU RTP stream test).
  - `scripts/verify-lab.sh` (full 55/55 5G SA + IMS regression suite passed).
- **Technical Documentation**:
  - `docs/IMS-CALL-FLOW-VALIDATION.md` detailing message traces, root-cause analyses, and Wireshark captures.

---

## [1.0.0] — 2026-07-18

### Added
- **5G SA Core Network** — Full Open5GS v2.8.0 deployment
  - AMF, SMF, UPF, NRF, AUSF, UDM, UDR, PCF, NSSF, BSF, SCP
- **RAN Simulator** — UERANSIM v3.3.0 (gNodeB + UE)
- **UE Registration** — Initial Registration with PLMN selection (001/01)
- **5G-AKA Authentication** — Authentication with Security Mode
- **PDU Session Establishment** — IPv4 session on DNN `internet` (SST:1, SD:0xFFFFFF)
- **User Plane** — GTP-U tunnel via TUN interface (`ogstun`, `10.45.0.x`)
- **Internet Connectivity** — End-to-end data path with NAT via UPF
- **Subscriber Management** — MongoDB with provisioned test subscriber
