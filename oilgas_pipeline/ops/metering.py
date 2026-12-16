"""Private usage reconciliation. Charges only at the authoritative billing grain."""

from collections import Counter
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D, ROUND_CEILING
import json
from math import ceil
from ops.session import OUT
from ops.limits import Budget

METRICS = ("input", "cache_read_input", "cache_write_input", "output")


def granular(rows):
    """A model can repeat in distinct calls. Aggregate arrays independently before alignment."""

    def unpack(field):
        grouped = {}
        for row in rows:
            meter = row["request_id"]
            array = row[field]
            array = (
                json.loads(array, parse_float=D) if isinstance(array, str) else array
            )
            if not isinstance(array, list) or not array:
                raise ValueError("missing granular records")
            for group in array:
                if not isinstance(group, dict) or not group:
                    raise ValueError("invalid usage entry")
                if "request_id" in group:
                    # Also accept the documented column/value representation.
                    group = {
                        group["request_id"]: {
                            group["service_type"]: {
                                group["model"]: {
                                    k: v
                                    for k, v in group.items()
                                    if k
                                    not in (
                                        "start_time",
                                        "request_id",
                                        "service_type",
                                        "model",
                                    )
                                }
                            }
                        }
                    }
                for call, payload in group.items():
                    if not call or not isinstance(payload, dict) or not payload:
                        raise ValueError("invalid call")
                    for service, models in payload.items():
                        if service == "start_time":
                            continue
                        if not service or not isinstance(models, dict) or not models:
                            raise ValueError("invalid service")
                        for model, values in models.items():
                            key = (meter, call, service, model)
                            if (
                                not model
                                or not isinstance(values, dict)
                                or not values
                                or not set(values) <= set(METRICS)
                            ):
                                raise ValueError("unknown usage grain")
                            for metric, value in values.items():
                                amount = D(str(value))
                                if (
                                    not amount.is_finite()
                                    or amount < 0
                                    or (field == "tokens_granular" and amount % 1)
                                ):
                                    raise ValueError("invalid quantity")
                                grouped.setdefault(key, Counter())[metric] += amount
        return grouped

    parents = {r["request_id"]: r.get("parent_request_id") for r in rows}
    if len(parents) != len(rows) or not all(parents):
        raise ValueError("duplicate meter or missing identity")
    tokens, credits = unpack("tokens_granular"), unpack("credits_granular")
    if tokens.keys() != credits.keys() or set(parents) != {k[0] for k in tokens}:
        raise ValueError("unmatched granular evidence")
    # A repeated child meter may already be included in a parent. Collapse only
    # exact repeated observations. Keep unmatched children explicitly pending.
    seen = {}
    for key, amounts in tokens.items():
        request, call, service, model = key
        node = request
        chain = set()
        while parents.get(node):
            if node in chain:
                raise ValueError("parent cycle")
            chain.add(node)
            node = parents[node]
        charges = credits[key]
        identity = (call, service, model)
        value = (node, dict(amounts), dict(charges))
        if seen.setdefault(identity, value) != value:
            raise ValueError("conflicting child attribution")
    return seen


def audit(rows):
    flat = granular(rows)
    reported = [D(str(r["token_credits"])) for r in rows]
    if not all(x.is_finite() and x >= 0 for x in reported):
        raise ValueError("invalid token credits")
    credits = sum(reported)
    measured = sum(sum(c.values()) for _, _, c in flat.values())
    tokens = Counter()
    for _, t, _ in flat.values():
        tokens.update(t)
    total = sum(tokens[k] for k in METRICS[:3])
    if not total:
        raise ValueError("missing input evidence")
    return dict(
        meters=len(rows),
        models=len(flat),
        tokens=dict(tokens),
        cache_read=tokens["cache_read_input"] / total
        if "cache_read_input" in tokens
        else None,
        cache_write=tokens["cache_write_input"] / total
        if "cache_write_input" in tokens
        else None,
        cache_read_credits=sum(
            c["cache_read_input"]
            for _, _, c in flat.values()
            if "cache_read_input" in c
        )
        if any("cache_read_input" in c for _, _, c in flat.values())
        else None,
        billed=credits,
        attributed=measured,
        unreconciled=credits - measured,
        pending_roots=len(
            {node for node, _, _ in flat.values()} - {r["request_id"] for r in rows}
        ),
    )


def performance(events):
    requests = {e["request"]: e for e in events}
    if not requests or len(requests) != len(events):
        raise ValueError("missing or duplicate execution")
    times = sorted(e["elapsed_ms"] for e in events)
    if not all(D(str(t)).is_finite() and t >= 0 for t in times):
        raise ValueError("invalid elapsed time")
    if not all(
        D(str(e["credits"])).is_finite() and D(str(e["credits"])) >= 0
        for e in events
        if e["credits"] is not None
    ):
        raise ValueError("invalid credits")
    correct = sum(e["outcome"] == "PASS" for e in events)
    scored = sum(e["outcome"] in ("PASS", "FAIL") for e in events)
    known = all(e["credits"] is not None for e in events) and scored == len(events)
    return dict(
        p50=times[ceil(0.50 * len(times)) - 1],
        p95=times[ceil(0.95 * len(times)) - 1],
        p99=times[ceil(0.99 * len(times)) - 1],
        requests=len(events),
        correct_rate=D(correct) / scored if scored else None,
        tools=sum(len(e["tools"]) for e in events),
        model_calls=sum(e["model_calls"] for e in events)
        if all(e["model_calls"] is not None for e in events)
        else None,
        correct=correct,
        unscored=sum(e["outcome"] not in ("PASS", "FAIL") for e in events),
        per_correct=sum(D(str(e["credits"])) for e in events) / correct
        if correct and known
        else None,
    )


def reconcile(prefix="meterHardening01"):
    """One historical cutoff. Retain all other reservations, even same-day already posted amounts."""
    from hashlib import sha256
    import sqlite3
    from contextlib import closing

    frozen = OUT / "allowance.sqlite"
    if (
        sha256(frozen.read_bytes()).hexdigest()
        != "ed1131920e4e8023c729746717af2a97a212c48fd12e33e568db89b5c5055f0a"
    ):
        raise ValueError("unrecognized historical ledger")

    def path(n):
        return OUT / f"{prefix}-{n}.json"

    balance, invoice, agents = [json.loads(path(i).read_bytes()) for i in (0, 1, 6)]
    successful = set()
    for f in OUT.glob("queries-*.jsonl"):
        for line in f.read_bytes().splitlines():
            rec = json.loads(line)
            if rec["code"] == "OK":
                successful.add(rec["query_id"])
    if any(
        e["query"] not in successful
        for e in (balance, invoice, agents, json.loads(path(5).read_bytes()))
    ):
        raise ValueError("missing metering provenance")
    b = Budget.from_trial(path(0), path(5), OUT / "continuation.sqlite")
    t = datetime.fromisoformat(balance["rows"][0]["observed_at"])
    cutoff = 309
    with (
        closing(sqlite3.connect(frozen.as_uri() + "?mode=ro", uri=True)) as src,
        b.connection() as db,
    ):
        db.execute("begin immediate")
        if db.execute(
            "select 1 from sqlite_master where name='spend_leases'"
        ).fetchone():
            raise PermissionError(
                "historical settlement cannot change a rolling ledger"
            )
        for table in (src, db):
            rows = table.execute(
                "select rowid,* from reservations where rowid<=309 order by rowid"
            ).fetchall()
            if table is src:
                original = rows
        if (
            rows != original
            or len(rows) != cutoff
            or rows[-1][4][:13] != "2026-12-15 15"
            or t - datetime.fromisoformat(rows[-1][4]).replace(tzinfo=timezone.utc)
            < timedelta(hours=6)
        ):
            raise ValueError("reservation range or reporting lag")
        daily = {
            r["service_type"]: D(r["billed"])
            for r in invoice["rows"]
            if r["usage_date"] == "2026-12-15"
        }
        if sum(D(r["token_credits"]) for r in agents["rows"]) != daily["CORTEX_AGENTS"]:
            raise ValueError("agent billing mismatch")
        # Deliberate overestimate. Charge the WHOLE reported account day to this
        # prefix (including non-project use and later costs), in addition to the
        # latest balance deduction, later holds and separate warehouse ledger.
        estimate = int(
            (sum(daily.values()) * 1000).to_integral_value(rounding=ROUND_CEILING)
        )
        held = sum(r[3] for r in rows if r[2] == "inference")
        previous = db.execute(
            "select cutoff from service_settlements where category='inference'"
        ).fetchone()
        if previous == (52,) and 0 < estimate < held:
            db.execute(
                "update service_settlements set cutoff=?,original=?,estimate=?,evidence=? where category='inference' and cutoff=52",
                (cutoff, held, estimate, invoice["query"]),
            )
        elif db.execute(
            "select cutoff,original,estimate,evidence from service_settlements where category='inference'"
        ).fetchone() != (cutoff, held, estimate, invoice["query"]):
            raise ValueError("settlement already advanced or no unused exposure")
        b.exposure(db)
    return b


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    from ops.usage import rollup

    parser = argparse.ArgumentParser(
        description="Read-only aggregate of local meter receipts"
    )
    command = parser.add_subparsers(dest="command", required=True).add_parser("rollup")
    command.add_argument("directory", type=Path)
    command.add_argument("--prefix", default="meter")
    args = parser.parse_args()
    print(json.dumps(rollup(args.directory, args.prefix), sort_keys=True, default=str))
