"""Pure logic used by test-ims-call.sh and measure-kpis.sh, kept here so it can be tested
without a live lab (tests/test_ims_checks.py)."""
import json
import sys


def charge_requests(caller, callee, call_id, duration):
    """The two charging events of a finished call, one per leg.

    The charging engine decides what each leg costs (docs/charging/charging-rules.md);
    a recipient at home gets NOT_CHARGED.
    """
    return [{
        "session_id": call_id,
        "leg": leg,
        "caller": f"sip:{caller}@ims.lab",
        "callee": f"sip:{callee}@ims.lab",
        "service_type": "voice",
        "duration": duration,
    } for leg in ("originating", "terminating")]


# --- Media check of test-ims-call.sh -------------------------------------------------------
# A call passes when each side received at least this share of the RTP packets the other side
# sent. 5 % is the most loss a G.711 call tolerates before speech breaks up. This is the "does
# audio flow" check; measure-kpis.sh applies the stricter quality target below.
MIN_RECEIVED_PCT = 95.0


def media_result(direction, sent, received):
    pct = round(100.0 * received / sent, 1) if sent else 0.0
    return {"direction": direction, "sent": sent, "received": received, "received_pct": pct,
            "ok": sent > 0 and pct >= MIN_RECEIVED_PCT}


def call_report(results):
    """(ok, text) lines for verify-lab.sh and validate-ims-call.sh, from the file test-ims-call.sh
    writes. Anything that was expected but not measured is a failure."""
    lines = []
    for ue in ("ue1", "ue2", "ue3"):
        ip = results.get("registrations", {}).get(ue)
        lines.append((bool(ip), f"[IMS-REG] {ue} SIP digest registration: " + (f"200 OK from {ip}" if ip else "failed")))
    calls = {(c["caller"], c["callee"]): c for c in results.get("calls", [])}
    for pair in (("ue1", "ue2"), ("ue1", "ue3")):
        name = " -> ".join(pair)
        call = calls.get(pair)
        if call is None or call.get("error"):
            lines.append((False, f"[IMS-CALL] {name}: {call['error'] if call else 'not measured'}"))
            continue
        lines.append((True, f"[IMS-CALL] {name}: answered (200 OK) and released (BYE), {call['duration']} s"))
        for m in call["media"]:
            lines.append((m["ok"], f"[IMS-RTP] {m['direction']}: {m['received']}/{m['sent']} packets received "
                                   f"({m['received_pct']}%, minimum {MIN_RECEIVED_PCT}%)"))
        billed = bool(call.get("charging_ok"))
        lines.append((billed, f"[IMS-CHG] {name}: charging events " + ("accepted for both legs" if billed else "failed")))
    return lines


# --- KPIs of measure-kpis.sh ---------------------------------------------------------------
PDD_MAX_MS = 200.0
CST_MAX_MS = 500.0
CSSR_MIN_PCT = 100.0
LOSS_MAX_PCT = 1.0      # same limit as the QoEPacketLossHigh alert
JITTER_MAX_MS = 20.0
MOS_MIN = 4.0


def analyze_rtp(packets, num_tx):
    """Loss, order and RFC 3550 jitter of one stream. Values that need two packets are None without them."""
    seqs = [p["seq"] for p in packets]
    received = len(set(seqs))
    jitter, intervals = 0.0, []
    for prev, cur in zip(packets, packets[1:]):
        gap = cur["arr"] - prev["arr"]
        intervals.append(gap * 1000.0)
        jitter += (abs(gap * 8000.0 - (cur["ts"] - prev["ts"])) - jitter) / 16.0  # 8000 Hz clock
    return {
        "tx_packets": num_tx,
        "rx_packets": received,
        "missing": num_tx - received,
        "out_of_order": sum(1 for a, b in zip(seqs, seqs[1:]) if b < a),
        "loss_pct": round(100.0 * (num_tx - received) / num_tx, 2),
        "jitter_ms": round(jitter / 8.0, 3) if intervals else None,
        "avg_interval_ms": round(sum(intervals) / len(intervals), 2) if intervals else None,
        "min_interval_ms": round(min(intervals), 2) if intervals else None,
        "max_interval_ms": round(max(intervals), 2) if intervals else None,
    }


def combine_rtp(streams):
    """Totals over the measured calls; the worst value where a total makes no sense."""
    if not streams:
        return None
    tx, rx = (sum(s[k] for s in streams) for k in ("tx_packets", "rx_packets"))

    def pick(fn, key):
        values = [s[key] for s in streams if s[key] is not None]
        return fn(values) if values else None

    return {
        "tx_packets": tx,
        "rx_packets": rx,
        "missing": tx - rx,
        "out_of_order": sum(s["out_of_order"] for s in streams),
        "sequence_continuous": tx == rx and not any(s["out_of_order"] for s in streams),
        "loss_pct": round(100.0 * (tx - rx) / tx, 2),
        "jitter_ms": pick(max, "jitter_ms"),
        "avg_interval_ms": pick(lambda v: round(sum(v) / len(v), 2), "avg_interval_ms"),
        "min_interval_ms": pick(min, "min_interval_ms"),
        "max_interval_ms": pick(max, "max_interval_ms"),
    }


def emodel_mos(loss_pct, delay_ms, jitter_ms):
    """R-factor and estimated MOS, ITU-T G.107 E-model for G.711 (Ie=0, Bpl=4.3)."""
    d = max(delay_ms + jitter_ms, 10.0)
    delay_impairment = 0.024 * d + (0.11 * (d - 177.3) if d >= 177.3 else 0.0)
    loss_impairment = 95.0 * loss_pct / (loss_pct + 4.3)
    r = max(0.0, min(100.0, 93.2 - delay_impairment - loss_impairment))
    mos = 1.0 if r <= 0 else 4.5 if r >= 100 else 1.0 + 0.035 * r + r * (r - 60.0) * (100.0 - r) * 7.0e-6
    return round(r, 2), round(mos, 2)


def kpi_result(label, attempts):
    """The report of one call type.

    Each attempt is {"error": text or None} plus, when the call was answered, "cst_ms", "pdd_ms",
    "forward" and "reverse" (analyze_rtp results). Nothing is assumed: what was not measured is
    None, and a KPI without a value fails.
    """
    answered = [a for a in attempts if a.get("cst_ms") is not None]
    errors = [a["error"] for a in attempts if a.get("error")]
    fwd = combine_rtp([a["forward"] for a in answered if a.get("forward")])
    rev = combine_rtp([a["reverse"] for a in answered if a.get("reverse")])
    legs = [leg for leg in (fwd, rev) if leg]
    both = len(legs) == 2

    def worst(values):
        values = list(values)
        return max(values) if values and None not in values else None

    pdd = worst(a.get("pdd_ms") for a in answered)
    cst = worst(a["cst_ms"] for a in answered)
    cssr = round(100.0 * len(answered) / len(attempts), 1) if attempts else None
    loss = worst(leg["loss_pct"] for leg in legs) if both else None
    jitter = worst(leg["jitter_ms"] for leg in legs) if both else None
    r_factor = mos = None
    if loss is not None and jitter is not None:
        r_factor, mos = emodel_mos(loss, max(cst / 4.0, 12.0), jitter)

    def status(value, ok):
        return "PASS" if value is not None and ok(value) else "FAIL"

    result = {
        "call_type": label,
        "attempts": len(attempts),
        "answered": len(answered),
        "errors": errors,
        "sip_kpis": {
            "pdd_ms": pdd, "pdd_target_ms": f"< {PDD_MAX_MS:g} ms", "pdd_status": status(pdd, lambda v: v < PDD_MAX_MS),
            "cst_ms": cst, "cst_target_ms": f"< {CST_MAX_MS:g} ms", "cst_status": status(cst, lambda v: v < CST_MAX_MS),
            "cssr_pct": cssr, "cssr_target_pct": f"{CSSR_MIN_PCT:g}%", "cssr_status": status(cssr, lambda v: v >= CSSR_MIN_PCT),
        },
        "rtp_kpis": {
            "forward_leg": fwd, "reverse_leg": rev,
            "overall_loss_pct": loss, "loss_status": status(loss, lambda v: v <= LOSS_MAX_PCT),
            "overall_jitter_ms": jitter, "jitter_status": status(jitter, lambda v: v < JITTER_MAX_MS),
            "sequence_status": "PASS" if both and all(leg["sequence_continuous"] for leg in legs) else "FAIL",
        },
        "voice_quality": {
            "codec": "G.711 PCMU (8000 Hz, 20 ms framing)",
            "r_factor": r_factor, "estimated_mos": mos, "mos_target": f">= {MOS_MIN}",
            "mos_status": status(mos, lambda v: v >= MOS_MIN),
            "methodology": "E-model (ITU-T G.107) from measured loss and jitter; one-way delay is estimated as CST/4",
        },
    }
    statuses = [v for part in ("sip_kpis", "rtp_kpis", "voice_quality")
                for k, v in result[part].items() if k.endswith("_status")]
    result["overall_status"] = "PASS" if not errors and set(statuses) == {"PASS"} else "FAIL"
    return result


def kpi_report(results, expected=("Domestic", "Roaming")):
    """(ok, text) lines for the KPI table and verify-lab.sh."""
    def show(value, unit):
        return "not measured" if value is None else f"{value:g}{unit}"

    lines = []
    for wanted in expected:
        r = next((r for r in results if wanted in r["call_type"]), None)
        if r is None:
            lines.append((False, f"[ASSUR] {wanted}: not measured"))
            continue
        sip, rtp, voice = r["sip_kpis"], r["rtp_kpis"], r["voice_quality"]
        lines += [(ok == "PASS", f"[ASSUR] {wanted}: {text}") for ok, text in (
            (sip["cssr_status"], f"call setup success {show(sip['cssr_pct'], '%')} "
                                 f"({r['answered']} of {r['attempts']} calls answered, target {sip['cssr_target_pct']})"),
            (sip["pdd_status"], f"post-dial delay {show(sip['pdd_ms'], ' ms')} (target {sip['pdd_target_ms']})"),
            (sip["cst_status"], f"call setup time {show(sip['cst_ms'], ' ms')} (target {sip['cst_target_ms']})"),
            (rtp["loss_status"], f"RTP loss {show(rtp['overall_loss_pct'], '%')} (target <= {LOSS_MAX_PCT:g}%)"),
            (rtp["sequence_status"], "RTP sequence " + ", ".join(
                f"{side} {leg['missing']} missing / {leg['out_of_order']} out of order" if leg else f"{side} not measured"
                for side, leg in (("forward", rtp["forward_leg"]), ("reverse", rtp["reverse_leg"])))),
            (rtp["jitter_status"], f"RTP jitter {show(rtp['overall_jitter_ms'], ' ms')} (target < {JITTER_MAX_MS:g} ms)"),
            (voice["mos_status"], f"estimated MOS {show(voice['estimated_mos'], '')} (target {voice['mos_target']})"),
        )]
        lines += [(False, f"[ASSUR] {wanted}: {e}") for e in r["errors"]]
    return lines


def main(argv):
    """ims_checks.py calls|kpis FILE: prints "PASS<TAB>text" or "FAIL<TAB>text" lines."""
    report = {"calls": call_report, "kpis": kpi_report}[argv[0]]
    try:
        with open(argv[1]) as f:
            lines = report(json.load(f))
    except (OSError, ValueError):
        lines = [(False, "no results: the measurement did not run to the end")]
    for ok, text in lines:
        print(f"{'PASS' if ok else 'FAIL'}\t{text}")


if __name__ == "__main__":
    main(sys.argv[1:])
