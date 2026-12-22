# Phase 5.6 — Erlang/OTP Telecom Charging Service REST API Reference

The Erlang/OTP Charging Service exposes a high-performance HTTP REST API on port `8085` managed by the **Cowboy HTTP Server**.

**Base URL:** `http://127.0.0.1:8085`

---

## 1. System & Health Endpoints

### 1.1 Health Check
- **Endpoint:** `GET /health`
- **Response:** `200 OK`
```json
{
  "otp_release": "25",
  "service": "charging-erlang",
  "status": "UP",
  "timestamp": "2026-08-16T13:16:56Z",
  "version": "1.0.0"
}
```

### 1.2 Telemetry & Metrics
- **Endpoint:** `GET /metrics`
- **Response:** `200 OK`
```json
{
  "active_accounts_count": 4,
  "operations_breakdown": {
    "balance_inquiry": 15,
    "rating_quote": 8,
    "reservation_hold": 5,
    "reservation_consume": 3
  },
  "service": "charging-erlang",
  "status": "HEALTHY",
  "total_available_balance": 88.13,
  "total_reserved_balance": 0.0,
  "total_revenue_charged": 16.89,
  "total_transactions_count": 12,
  "uptime_seconds": 128
}
```

---

## 2. Account & Balance Management

### 2.1 Get Subscriber Balance
- **Endpoint:** `GET /v1/accounts/:account_id/balance`
- **Example:** `GET /v1/accounts/acc-ue3/balance`
- **Response:** `200 OK`
```json
{
  "account_id": "acc-ue3",
  "balance_available": 30.0,
  "balance_consumed": 0.0,
  "balance_reserved": 0.0,
  "currency": "LAB",
  "imsi": "602030000000003",
  "msisdn": "+201000000003",
  "name": "UE3 Roaming Subscriber",
  "plmn": "602/03",
  "rate_plan": "premium-roaming",
  "serving_plmn": "218/90",
  "sip_uri": "sip:ue3@ims.lab",
  "status": "ACTIVE"
}
```

### 2.2 Account Top-Up
- **Endpoint:** `POST /v1/accounts/:account_id/topup`
- **Payload:**
```json
{
  "amount": 20.0,
  "description": "Retail Recharge Voucher"
}
```
- **Response:** `200 OK`

### 2.3 View Account Transaction History
- **Endpoint:** `GET /v1/accounts/:account_id/transactions`
- **Example:** `GET /v1/accounts/acc-ue3/transactions`
- **Response:** `200 OK`
```json
{
  "account_id": "acc-ue3",
  "count": 3,
  "transactions": [
    {
      "amount": 30.0,
      "balance_after": 30.0,
      "balance_before": 0.0,
      "created_at": "2026-08-16T13:16:56Z",
      "description": "Initial subscriber account credit",
      "reference_id": "init",
      "reference_type": "seed",
      "transaction_id": "tx-init-acc-ue3",
      "transaction_type": "TOPUP"
    },
    {
      "amount": 0.0,
      "balance_after": 29.5,
      "balance_before": 30.0,
      "description": "Session reservation hold (0.5000 LAB)",
      "reference_id": "sess-ue3-01",
      "reference_type": "reservation",
      "transaction_id": "tx-res-12",
      "transaction_type": "RESERVE"
    },
    {
      "amount": -0.5,
      "balance_after": 29.5,
      "balance_before": 30.0,
      "description": "Consumed reservation: charge for voice (0.5000 LAB)",
      "reference_id": "sess-ue3-01",
      "reference_type": "rated_usage",
      "transaction_id": "tx-cons-14",
      "transaction_type": "CHARGE"
    }
  ]
}
```

---

## 3. Rating & Pricing Quotation

### 3.1 Quote Usage Rating
- **Endpoint:** `POST /v1/rating/quote`
- **Request (UE3 Roaming Voice, 10s):**
```json
{
  "account_id": "acc-ue3",
  "destination": "roaming_vplmn",
  "duration": 10.0,
  "service_type": "voice"
}
```
- **Response:** `200 OK`
```json
{
  "account_id": "acc-ue3",
  "billable_units": 10,
  "currency": "LAB",
  "destination_type": "roaming_vplmn",
  "explanation": "Rated under tariff-premium-roaming-voice (voice/roaming_vplmn): setup 0.1000 LAB + 10 units @ 0.0400 LAB/1 units = 0.5000 LAB",
  "service_type": "voice",
  "setup_charge": 0.1,
  "source_units": 10.0,
  "tariff_id": "tariff-premium-roaming-voice",
  "total_charge": 0.5,
  "usage_charge": 0.4
}
```

---

## 4. Prepaid Session Credit Control

All three calls accept an optional `leg` (`originating`, the default, or `terminating`). A hold expires after one hour. See [Charging Rules](charging-rules.md).

### 4.1 Reserve Session Balance
- **Endpoint:** `POST /v1/charging/reserve`
- **Payload:**
```json
{
  "account_id": "acc-ue3",
  "estimated_amount": 0.50,
  "service_type": "voice",
  "session_id": "call-sess-99"
}
```
- **Response:** `200 OK`
```json
{
  "account_id": "acc-ue3",
  "available_balance": 29.5,
  "currency": "LAB",
  "reservation_id": "res-22",
  "reserved_amount": 0.5,
  "reserved_balance": 0.5,
  "session_id": "call-sess-99",
  "status": "ACTIVE"
}
```

### 4.2 Consume Session Reservation
- **Endpoint:** `POST /v1/charging/consume`
- **Payload:**
```json
{
  "account_id": "acc-ue3",
  "actual_charge": 0.50,
  "session_id": "call-sess-99"
}
```
- **Response:** `200 OK`
```json
{
  "account_id": "acc-ue3",
  "actual_charge": 0.5,
  "available_balance": 29.5,
  "consumed_balance": 0.5,
  "currency": "LAB",
  "refund_amount": 0.0,
  "reserved_balance": 0.0,
  "session_id": "call-sess-99",
  "status": "CONSUMED"
}
```

### 4.3 Refund / Release Reservation Hold
- **Endpoint:** `POST /v1/charging/refund`
- **Payload:**
```json
{
  "account_id": "acc-ue1",
  "session_id": "call-sess-cancel"
}
```
- **Response:** `200 OK`
```json
{
  "account_id": "acc-ue1",
  "available_balance": 50.0,
  "currency": "LAB",
  "refunded_amount": 2.0,
  "reserved_balance": 0.0,
  "session_id": "call-sess-cancel",
  "status": "RELEASED"
}
```

---

## 5. Financial Reconciliation

- **Endpoint:** `GET /v1/reconciliation`
- **Response:** `200 OK`
```json
{
  "accounts_audited": 4,
  "anomalies": [],
  "anomalies_count": 0,
  "status": "PASS",
  "total_available": 88.13,
  "total_consumed": 16.89,
  "total_reserved": 0.0,
  "total_topups": 105.02
}
```

---

## 6. Fault Simulation & Supervision Test

- **Endpoint:** `POST /v1/fault/simulate`
- **Response:** `200 OK`
```json
{
  "message": "Simulated worker fault injected. Supervisor will restart charging_server."
}
```

> **Ledger.** With `CHARGING_LEDGER_FILE` set (the default in `run-erlang-charging.sh`)
> the restarted worker reloads the ledger from disk. Without it state is in memory
> and a restart re-seeds every account.

---

## 7. Call Charging Events, Validation & Error Semantics

### 7.1 Charge a completed call
- **Endpoint:** `POST /v1/charging/events` (alias `POST /v1/charging/call`)
- **Required:** `session_id` or `call_id` (the idempotency key; JSON numbers are
  normalised to strings) and `duration` (alias `duration_seconds` or `units`).
- **Optional:** `leg` (`originating` or `terminating`), `account_id` (must be the caller, or the
  callee for the terminating leg; otherwise resolved from them), `service_type` (default `voice`).
- **Data:** `service_type: "data"` requires `dnn`; the quantity is in bytes.
- One request bills one leg. Who pays and how much is in [Charging Rules](charging-rules.md).

```json
{
  "session_id": "call-ue1-ue2-1764150000@10.46.0.10",
  "account_id": "acc-ue1",
  "caller": "sip:ue1@ims.lab",
  "callee": "sip:ue2@ims.lab",
  "service_type": "voice",
  "duration": 10.0
}
```

- **First request:** `200 OK` with `"status": "CHARGED"`, `transaction_id`,
  `tariff_id`, `destination_type` (the classification the tariff was selected
  with), `total_charge`, `available_balance` and `consumed_balance`.
- **Nothing due** (recipient at home, zero seconds): `200 OK` with `"status": "NOT_CHARGED"`.
- **Replay of the same leg:** `200 OK` with `"status": "EXISTING"`; the
  response reports the account, `transaction_id` and `total_charge` of the
  original CHARGE entry, and no second debit is made — even if the replay names
  a different or unknown account.

### 7.2 Validation errors

| Condition | HTTP | Message |
| --- | --- | --- |
| No `session_id` / `call_id` | `400` | `Missing required field: session_id or call_id` |
| No `duration` / `duration_seconds` / `units` | `400` | `Missing required field: duration` |
| Non-numeric, negative or non-finite usage quantity | `400` | `... invalid_units` |
| `caller` / `callee` / `session_id` of the wrong JSON type | `400` | `... invalid_caller` / `invalid_callee` / `invalid_session_id` |
| Non-numeric or negative `actual_charge` on `/v1/charging/consume` | `400` | `... invalid_charge_amount` (reservation stays `ACTIVE`) |
| Data event without `dnn` | `400` | `... missing_dnn` |
| Account or caller cannot be resolved | `404` | `Account not found` |
| `account_id` is not the paying party, or does not hold the reservation | `403` | `... account_mismatch` |
| Account is not `ACTIVE` and has no open hold for the leg | `403` | `... account_not_active` |
| Leg already charged, or its reservation is consumed, released or expired | `409` | `... already_charged`, `reservation_...` |
| Charge exceeds available balance | `402` | `Insufficient balance for call charging` |
| Unexpected exception while handling the request | `500` | `... internal_error` |

`/v1/rating/quote` applies the same usage-quantity rules: numeric strings such as
`"60"` are accepted, anything else that is not a non-negative number returns `400`.

An unexpected exception is caught inside `charging_server`, logged with a
depth-limited stack trace, and answered with `internal_error`; the ledger state is
kept. Malformed requests therefore cannot trigger the supervisor restart described
in section 6.

---

## 8. Network Exposure & Cross-Site Requests

The charging API has no authentication, so both implementations on `:8085`
(Erlang/OTP and the Python fallback `services/charging-server.py`) limit who can
reach it:

| Setting | Default | Effect |
| --- | --- | --- |
| `CHARGING_HOST` | `127.0.0.1` | Listen address (Erlang: overrides the `http_ip` application setting). |
| `CHARGING_ALLOW_REMOTE` | unset | Must be `1` for a non-loopback `CHARGING_HOST` such as `0.0.0.0`; otherwise the service refuses to start. |
| `CHARGING_ALLOWED_HOSTS` | unset | Extra `Host` header values to serve (`name`, `name:port`, `[v6]:port`, comma-separated). |

Request checks, applied before routing:

| Condition | HTTP |
| --- | --- |
| `Host` is not `127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>`, the configured bind address or a `CHARGING_ALLOWED_HOSTS` entry (DNS rebinding) | `403` |
| `Origin` header present and not this server's own origin (a page on another site, or `null`) | `403` |
| `Sec-Fetch-Site` present and not `same-origin` / `none` | `403` |
| `POST` with a body whose `Content-Type` is not `application/json` (e.g. a `text/plain` or form post) | `415` |

The service sends no CORS headers. Legitimate clients (the Control Center
backend, `test-ims-call.sh`, the verify scripts, `curl`) are not browsers and are
unaffected. A body-less `POST` such as `/v1/fault/simulate` from `curl` still
works, but the same request from a web page is rejected because the browser
adds `Origin` / `Sec-Fetch-Site`. None of this is authentication: any process on
the host can still call the API.
