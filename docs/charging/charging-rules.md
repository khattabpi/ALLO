# Charging Rules

These rules apply to both billing engines. The Erlang service is the reference; the Python
engine must give the same answer. `tests/charging-cases.json` holds one set of cases that
runs against both over HTTP.

## Who pays for a voice call

A call has two **legs**, as in a real network where the originating and the terminating
side each report to the charging system:

| Leg | Who | Pays |
| :--- | :--- | :--- |
| `originating` | caller at home | domestic rate, wherever the other party is |
| `originating` | roaming caller | roaming rate of the caller's plan |
| `terminating` | recipient at home | nothing |
| `terminating` | roaming recipient | roaming rate of the recipient's plan (the roaming incoming leg) |

- A subscriber is roaming when `serving_plmn` is set and differs from `plmn`. The caller
  never pays more because the *other* party roams.
- The incoming leg reuses the plan's `roaming_vplmn` voice tariff. There is no separate
  incoming rate.
- An unanswered or zero-second call costs 0 on both legs, setup fee included.

Example, 10 seconds:

| Call | Originating leg | Terminating leg |
| :--- | :--- | :--- |
| UE1 → UE2 | UE1 0.25 | - |
| UE1 → UE3 (roaming) | UE1 0.25 | UE3 0.50 |
| UE3 (roaming) → UE1 | UE3 0.50 | - |

## One request bills one leg

`POST /v1/charging/events` bills one leg, so a caller with no credit does not affect the
recipient's leg. The leg comes from the optional `leg` field. Without it, the leg is
`terminating` when `account_id` is the callee, otherwise `originating`.

- The payer must be a party of the call. An `account_id` that is not the caller (or not the
  callee, for the terminating leg) gets `403`.
- An unknown caller gets `404`. The recipient is never charged in the caller's place.
- When nothing is due (home recipient, zero seconds) the answer is `NOT_CHARGED` with a
  total of 0. Nothing is written to the ledger.
- The price class comes from the account, not from a `destination` field in the event. The
  quote endpoint still accepts `destination` for "what if I were roaming" questions.

## A leg is billed once

The idempotency key is the session (Call-ID) for the originating leg and
`<session>#terminating` for the terminating leg. `#` is not allowed in a SIP Call-ID, so the
two cannot collide.

- Repeating an event returns `EXISTING` with the first transaction.
- `reserve`, `consume` and `refund` take the same optional `leg` field.
- A charge event for a leg that has an active hold settles that hold: it takes the charge
  and releases the rest. A later `consume` gets `409`, so reserve + event + consume bills once.
- A leg that is already charged cannot be reserved again (`409`).
- `consume` and `refund` get `403` when `account_id` is not the account that holds the
  reservation.
- Reconciliation reports `FAIL` when a leg has more than one charge.

### Charge events and `rate-cdrs`

A call is reported by the call script as charge events, and `rate-cdrs` can bill the CDRs of
the S-CSCF later. The Python service and `rate-cdrs` share one database, so `rate-cdrs` skips
every leg that an event has already billed. Do not send an event for a call after `rate-cdrs`
has billed it: events know only the Call-ID, not the CDR. The Erlang service has its own ledger;
use either its events or `rate-cdrs` as your bill, not the sum of both.

## Requests

- A field that is `null` counts as missing. An empty text is an error.
- Quantities and amounts are numbers, or text holding a plain decimal, up to 10^15.
- An account is found by its id, IMSI, MSISDN, SIP URI (`sip:ue1@ims.lab` or
  `sip:<IMSI>@ims.lab`) or short name (`ue1`, `1`).
- Money is rounded half up to 4 decimals.

## Reservations expire

A hold lasts one hour. After that it is released to the available balance and `consume`
gets `409`. The usage can still be billed with a charge event.

## Accounts

Only an `ACTIVE` account can reserve credit or be charged (`403` otherwise). A hold that was
taken while the account was active can still be settled or released. Top-ups are always accepted.

## Data

Data is billed in bytes with `service_type: "data"`. The `dnn` is required, because it decides
between the paid internet tariff and the zero-rated IMS bearer.

## Top-ups

A top-up with a `reference_id` is credited once per account. Numbers and text are the same
reference (`123` and `"123"`). `init` and `initial_seed` mark the opening balance and are refused.

## Older records

- `rate-cdrs` reads every stored CDR again on each run. A call that was already billed under the
  old rule (home caller paid the roaming rate) keeps that charge and gets no extra incoming leg.
- An older Erlang ledger holds UE3's incoming charge under the plain Call-ID. A replay still
  finds it and does not charge UE3 again.
