"""Pure logic used by test-ims-call.sh and measure-kpis.sh, kept here so it can be tested
without a live lab (tests/test_ims_checks.py)."""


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
