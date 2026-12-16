"""Reconcile posted Snowflake usage to exact lease IDs, never estimates to estimates.

The independent monitor signs posted-day-v1 with account (SHA256 of uppercase
account), UTC day, observed_at, balance_query, invoice_query, currency_query,
billed (service type to daily billed credits), usage_usd, holds (sorted IDs),
proof (SHA256 of retained matched request IDs and invoice rows), complete=true
and reflected_in_balance=true. Sign only when all listed IDs are covered by
the posted balance and the account daily invoice. Omit unresolved work,
cross-midnight work without a full-day match, storage accruing afterward,
unposted services and external costs. No timeout is proof of completion.
Later findings may remove a match, restoring the original reservation.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
import json
import re

from ops.allowance import (
    QUERY,
    _now,
    _policy,
    _public,
    _tables,
    _verify_db,
    canonical,
    database,
    digest,
    require,
    utc,
    verify,
)


def _posted(proof):
    observed = utc(proof["observed_at"])
    day = datetime.combine(date.fromisoformat(proof["day"]), time.min, timezone.utc)
    queries = [proof[k] for k in ("balance_query", "invoice_query", "currency_query")]
    billed = proof["billed"]
    holds = proof["holds"]
    require(
        observed >= day + timedelta(days=1, hours=72)
        and proof["day"] == day.date().isoformat()
        and proof["complete"] is True
        and proof["reflected_in_balance"] is True
        and len(set(queries)) == 3
        and all(re.fullmatch(QUERY, q) for q in queries)
        and re.fullmatch("[0-9a-f]{64}", proof["proof"])
        and isinstance(billed, dict)
        and billed
        and all(re.fullmatch("[A-Z0-9_]+", key) for key in billed)
        and holds == sorted(set(holds))
        and all(re.fullmatch("[0-9a-f]{64}", key) for key in holds),
        "incomplete settlement evidence",
    )
    credits = [Decimal(str(x)) for x in billed.values()]
    require(
        all(
            n.is_finite() and n >= 0
            for n in [*credits, Decimal(str(proof["usage_usd"]))]
        ),
        "invalid posted usage",
    )
    return (
        day.timestamp(),
        observed.timestamp(),
        int((sum(credits) * 1000).to_integral_value(rounding=ROUND_CEILING)),
    )


def apply_settlements(db, totals):
    """Check provenance and deduct only IDs the latest protected revision covers."""
    leases = {}
    for key, reserved, category, amount, starts, ends, state in db.execute(
        """select l.id, l.amount, r.category,r.amount,l.starts,l.ended,l.state
           from spend_leases l left join reservations r on r.operation=l.id"""
    ):
        require(
            reserved == amount and amount > 0 and category in totals,
            "unmatched reservation",
        )
        if state in ("closed", "failed") and ends is not None:
            leases[key] = (category, amount, starts, ends)
    matched = set()
    for day, observed, code, billed, blob in db.execute(
        """select day,observed,proof,billed,holds from spend_settlements s
           where observed=(select max(observed) from spend_settlements where day=s.day)"""
    ):
        envelope = json.loads(blob)
        proof = verify(envelope, _public(), "posted-day-v1")
        start, stamp, credits = _posted(proof)
        require(
            (proof["day"], stamp, digest(envelope), credits)
            == (day, observed, code, billed),
            "damaged settlement",
        )
        for key in proof["holds"]:
            require(key in leases and key not in matched, "unmatched or repeated lease")
            category, amount, opened, closed = leases[key]
            require(
                start <= opened <= closed <= start + 86400
                and totals[category] >= amount,
                "lease outside daily invoice",
            )
            # The received balance already excludes this invoice. Do not add
            # its billed amounts to the posted balance for a second time.
            totals[category] -= amount
            matched.add(key)


def settle(envelope):
    from ops.limits import Budget

    p, _ = _policy()
    proof = verify(envelope, _public(), "posted-day-v1")
    _, observed, billed = _posted(proof)
    code = digest(envelope)
    with database() as db:
        _tables(db)
        _verify_db(db, p, persist=True)
        before = Budget.tally(db)
        if db.execute(
            "select 1 from spend_settlements where proof=?", (code,)
        ).fetchone():
            return {"proof": code, "state": "already applied", "change_milli": 0}
        previous = db.execute(
            "select max(day),coalesce(max(observed),0) from spend_settlements"
        ).fetchone()
        require(
            proof["balance_query"] == p["balance_query"]
            and previous[1]
            <= observed
            <= utc(p["observed_at"]).timestamp()
            <= _now().timestamp()
            and not db.execute(
                "select 1 from spend_settlements where day=? and observed>=?",
                (proof["day"], observed),
            ).fetchone()
            and (
                previous[0] is None
                or proof["day"] >= previous[0]
                or db.execute(
                    "select 1 from spend_settlements where day=?", (proof["day"],)
                ).fetchone()
            ),
            "stale settlement or conflicting balance",
        )
        db.execute(
            "insert into spend_settlements values(?,?,?,?,?)",
            (proof["day"], observed, code, billed, canonical(envelope)),
        )
        after = Budget.tally(db)
        return {
            "proof": code,
            "state": "applied",
            "change_milli": sum(after.values()) - sum(before.values()),
        }
