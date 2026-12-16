"""Read-only accounting of local Snowflake receipts and restricted telemetry.

Meter extracts use {query, rows, observed_at}. Older batches take their UTC
extraction watermark from the matching <prefix>-0.json balance observation.
Never add a tool ledger, a token-based diagnostic or a reservation to billed
credits. Missing evidence remains pending even after the reporting lag.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D
import json
import re

from ops.allowance import QUERY, digest, utc
from ops.metering import audit, granular, performance

GRAINS = {
    "balance": "date currency",
    "invoice": "usage_date service_type",
    "currency": "usage_date service_type currency balance_source billing_type",
    "agent": "request_id",
    "analyst": "start_time",
    "function": "query_id start_time end_time function_name model_name warehouse_id",
    "search": "usage_date database_name schema_name service_id consumption_type model_name",
    "storage": "usage_date",
    "warehouse": "warehouse_name start_time",
    "queries": "query_id",
    "attribution": "query_id",
    "rates": "date service_type rating_type currency effective_rate",
}


def _source(row):
    for name, field in (
        ("balance", "free_usage_balance"),
        ("invoice", "billed"),
        ("currency", "usage_in_currency"),
        ("rates", "effective_rate"),
        ("agent", "token_credits"),
        ("analyst", "request_count"),
        ("function", "function_name"),
        ("search", "consumption_type"),
        ("storage", "storage_bytes"),
        ("attribution", "credits_attributed_compute"),
        ("queries", "query_id"),
        ("warehouse", "warehouse_name"),
    ):
        if field in row:
            return name


def _total(rows, key):
    if not rows or any(r.get(key) is None for r in rows):
        return None
    numbers = [D(str(r[key])) for r in rows]
    if not all(x.is_finite() for x in numbers):
        raise ValueError("invalid usage")
    return sum(numbers)


def _input(rows):
    # This is a token share, not an application cache hit rate or a savings estimate.
    if not rows:
        return None
    report = audit(rows)
    return {
        k: report[k]
        for k in ("meters", "tokens", "cache_read", "cache_write", "cache_read_credits")
    }


def agents(rows):
    usable = []
    errors = Counter()
    for row in rows:
        if row.get("token_credits") is None or not all(
            row.get(k) for k in ("tokens_granular", "credits_granular")
        ):
            errors["missing_granularity"] += 1
            continue
        try:
            audit([row])
        except (ValueError, TypeError, KeyError, ArithmeticError):
            errors["invalid_granularity"] += 1
            continue
        usable.append(row)
    if not usable:
        return dict(state="UNKNOWN", meters=len(rows), pending=dict(errors))
    # Count each (call, service, model) once even if it appears on both
    # parent and child. Never add the child sample back to the outer sample.
    report = audit(usable)
    report["meter_token_credits"] = report.pop("billed")
    report.update(
        state="PENDING"
        if errors or report["pending_roots"] or report["unreconciled"]
        else "MATCHED",
        pending=dict(errors),
        outer=_input([r for r in usable if not r.get("parent_request_id")]),
        child=_input([r for r in usable if r.get("parent_request_id")]),
        sql_credits_observed=_total(rows, "sql_credits"),
        function_credits_observed=_total(rows, "function_credits"),
    )
    return report


def rollup(directory, prefix="meter"):
    if not directory.is_dir() or not re.fullmatch("[A-Za-z0-9_-]+", prefix):
        raise ValueError("meter receipt directory and prefix required")
    records = defaultdict(dict)
    watermarks = {}
    queries = {}
    pending = Counter()
    changes = Counter()
    same = 0
    files = set(directory.glob(prefix + "*-*.json"))
    if prefix == "meter":
        # A later capability check can also return a revised trial balance.
        files.update(directory.glob("senseMeter-*.json"))
    for file in sorted(files):
        key, suffix = file.stem.rsplit("-", 1)
        if not suffix.isdigit():
            continue
        doc = json.loads(file.read_bytes())
        q = doc.get("query")
        if not re.fullmatch(QUERY, q or "") or not isinstance(doc.get("rows"), list):
            pending["unverified_receipt"] += 1
            continue
        if q in queries and digest(doc["rows"]) != queries[q]:
            raise ValueError("conflicting metering receipt")
        queries[q] = digest(doc["rows"])
        if not doc["rows"]:
            pending["empty_receipt"] += 1
            continue
        if doc["rows"][0].get("observed_at") and "free_usage_balance" in doc["rows"][0]:
            watermarks[key] = doc["rows"][0]["observed_at"]
        stamp = doc.get("observed_at") or watermarks.get(key)
        if not stamp:
            pending["missing_watermark"] += 1
            continue
        observed = utc(stamp)
        for row in doc["rows"]:
            source = _source(row)
            if not source:
                pending["unrecognized_source"] += 1
                continue
            if source == "agent" and row.get("agent_database_name") not in {
                "OILGAS_GOLD_DEV",
                "OILGAS_GOLD_PROD",
            }:
                pending["outside_project"] += 1
                continue
            if source == "warehouse" and "start_time" not in row:
                # Historical cumulative diagnostics are not additive.
                pending["non_hourly_warehouse"] += 1
                continue
            grain = tuple(row.get(k) for k in GRAINS[source].split())
            if not any(grain):
                pending["missing_identity"] += 1
                continue
            prior = records[source].get(grain)
            if prior:
                when, old = prior
                if observed < when:
                    continue
                if row == old:
                    same += 1
                elif observed == when:
                    if any(old[k] != row[k] for k in old.keys() & row.keys()):
                        raise ValueError("conflicting metering grain")
                    row = {**old, **row}
                else:
                    changes[source] += 1
            records[source][grain] = observed, row

    def values(source):
        return [row for _, row in records[source].values()]

    by_day = defaultdict(list)
    alerts = []
    for item in values("invoice"):
        by_day[item["usage_date"]].append(item)
    for day, entries in by_day.items():
        for row in entries:
            if all(
                row.get(k) is not None
                for k in ("compute", "cloud", "adjustment", "billed")
            ) and (
                sum(D(str(row[k])) for k in ("compute", "cloud", "adjustment"))
                != D(str(row["billed"]))
            ):
                alerts.append("inspect invoice adjustment " + day)
    balance = max(values("balance"), key=lambda r: r["date"], default={})
    dollars = [row for row in values("currency") if row["currency"] == "USD"]
    if balance:
        if any(
            D(balance[k]) != 0
            for k in ("capacity_balance", "on_demand_consumption_balance")
        ):
            alerts.append("paid account evidence")
        observed = utc(balance["observed_at"])
        if (
            not 0 <= (datetime.now(timezone.utc) - observed).total_seconds() < 86400
            or balance["date"] != observed.date().isoformat()
        ):
            alerts.append("refresh entitlement")
        if not any(
            x["date"] == observed.date().isoformat() and x["currency"] == "USD"
            for x in values("rates")
        ):
            alerts.append("refresh rates")
    else:
        alerts.append("no verified balance")
    if not by_day:
        alerts.append("no invoice evidence")
    if not dollars:
        alerts.append("posted currency unavailable")
    agent = agents(values("agent"))
    if agent["state"] != "MATCHED":
        alerts.append("pending agent attribution")
    if pending:
        alerts.append("inspect pending sources")
    return dict(
        state="INCOMPLETE" if alerts else "OBSERVED",
        alerts=alerts,
        sources={k: len(records[k]) for k in GRAINS},
        proof=digest(queries),
        receipt_count=len(queries),
        duplicates=same,
        revisions=dict(changes),
        pending=dict(pending),
        latest_balance={
            k: balance.get(k)
            for k in ("date", "observed_at", "currency", "free_usage_balance")
        },
        daily_billed={d: _total(r, "billed") for d, r in by_day.items()},
        account_billed_credits=_total(values("invoice"), "billed"),
        billed_by_service={
            service: _total(
                [r for r in values("invoice") if r["service_type"] == service], "billed"
            )
            for service in {r["service_type"] for r in values("invoice")}
        },
        posted_usd=_total(dollars, "usage_in_currency"),
        diagnostics=dict(
            agent=agent,
            analyst=_total(values("analyst"), "credits"),
            function=_total(values("function"), "credits"),
            search=_total(values("search"), "credits"),
            warehouse=_total(values("warehouse"), "compute"),
            query_compute=_total(values("attribution"), "credits_attributed_compute"),
            storage_byte_days=_total(values("storage"), "storage_bytes"),
        ),
    )


def correlate(event, *, meters, spans, queries, messages, verdict=None):
    """Join a redacted execution to independent receipts. Never infer PASS
    from a successful transport, agent response or presence of a span.
    """

    def index(rows, field):
        result = {}
        for row in rows:
            key = row.get(field)
            if not key or result.setdefault(key, row) != row:
                raise ValueError("missing or conflicting correlation identity")
        return result

    meter = index(meters, "request_id")
    history = index(queries, "query_id")
    message = index(messages, "request_id")
    ids = set()
    trace_ids = set()
    tools = []
    reasons = set()
    executions = event["executions"]
    if not executions:
        reasons.add("no execution")
    for receipt in executions:
        rid = receipt.get("request_id") or receipt.get("request")
        qid = receipt.get("query")
        role = receipt.get("role") or event.get("role")
        if not rid or rid in ids or not role or not receipt.get("version"):
            reasons.add("identity")
            continue
        ids.add(rid)
        usage = meter.get(rid, {})
        if (
            not usage
            or usage.get("role_name") != role
            or usage.get("agent_name") != receipt.get("agent")
            or not receipt.get("agent")
            or usage.get("agent_database_name")
            != "OILGAS_GOLD_" + str(receipt.get("environment"))
            or usage.get("agent_schema_name") != "AI_" + str(event.get("release"))
            or usage.get("parent_request_id") != receipt.get("parent_request_id")
        ):
            reasons.add("usage")
        observed = [
            s for s in spans if rid in (s.get("request_id"), s.get("agent_request"))
        ]
        traces = {s.get("trace_id") for s in observed}
        if (
            len(traces) != 1
            or not all(traces)
            or any(
                s.get("principal_role") != role
                or s.get("version_name") != receipt["version"]
                for s in observed
            )
            or (receipt.get("trace_id") and receipt["trace_id"] not in traces)
        ):
            reasons.add("trace")
        trace_ids.update(traces - {None})
        reported = {s["sql_id"] for s in observed if s.get("sql_id")}
        actual = {i for t in receipt["tools"] for i in t.get("queries", [])}
        if reported != actual or any(
            s.get("status") not in ("SUCCESS", "success", "OK")
            for s in observed
            if s.get("sql_id")
        ):
            reasons.add("SQL proof")
        for query in reported | actual | ({qid} if qid else set()):
            row = history.get(query, {})
            if row.get("role_name") != role or row.get("execution_status") != "SUCCESS":
                reasons.add("query")
        if (
            receipt.get("message_id")
            or receipt.get("thread_id")
            or usage.get("thread_id")
        ):
            m = message.get(rid, {})
            if (
                not m
                or not receipt.get("message_id")
                or not receipt.get("thread_id")
                or str(m.get("thread_id")) != str(usage.get("thread_id"))
                or any(
                    str(m.get(k)) != str(receipt.get(k))
                    for k in ("thread_id", "message_id")
                )
            ):
                reasons.add("message")
        for tool in receipt["tools"]:
            if tool.get("status") != "success" or tool.get("error"):
                reasons.add("tool")
            tools.append(tool["name"])
    if any(
        m.get("parent_request_id") in ids and key not in ids for key, m in meter.items()
    ):
        reasons.add("unmatched child")
    rows = [meter[i] for i in ids if i in meter]
    if agents(rows)["state"] != "MATCHED":
        reasons.add("granularity")
    flat = granular(rows) if not reasons else {}
    return dict(
        request=event["request"],
        elapsed_ms=event["elapsed_ms"],
        tools=tools,
        trace_ids=sorted(trace_ids),
        missing=sorted(reasons),
        model_calls=len(flat) if flat else None,
        credits=sum(sum(c.values()) for _, _, c in flat.values()) if flat else None,
        outcome=verdict if not reasons and verdict in {"PASS", "FAIL"} else "UNKNOWN",
        **{
            k: event.get(k)
            for k in ("release", "model", "agent", "intent", "principal", "started_at")
        },
    )


def summarize(events, *, by="release"):
    if by not in {"release", "model", "agent", "intent", "principal", "started_at"}:
        raise ValueError("unapproved aggregation")
    groups = defaultdict(list)
    for event in events:
        key = event.get(by)
        if key and by == "started_at":
            key = utc(key).replace(minute=0, second=0, microsecond=0).isoformat()
        groups[key or "UNKNOWN"].append(event)
    return {key: performance(rows) for key, rows in groups.items()}


def alerts(events, baseline):
    """Use a caller-selected matched successful baseline for advisory SLOs.
    This never changes release acceptance thresholds.
    """
    recent, prior = performance(events), performance(baseline)
    if prior["unscored"] or not prior["correct"] or prior["per_correct"] is None:
        raise ValueError("baseline requires complete measurements and outcomes")
    result = []
    if recent["unscored"] or recent["per_correct"] is None:
        result.append("collect missing evidence")
    if recent["p95"] > prior["p95"] or recent["p99"] > prior["p99"]:
        result.append("investigate latency")
    if (
        recent["per_correct"] is not None
        and recent["per_correct"] > prior["per_correct"]
    ):
        result.append("investigate cost per correct answer")
    if (
        recent["correct_rate"] is not None
        and recent["correct_rate"] < prior["correct_rate"]
    ):
        result.append("investigate accuracy")
    return result


def poll(fetch, *, hold, timeout, interval):
    """Poll only within a caller's monitor lease. Repeated calls may load
    persisted receipts from later scheduled windows after reporting lag.
    """
    import time

    if timeout <= 0 or interval <= 0:
        raise ValueError("bounded positive polling window required")
    stop = time.monotonic() + min(timeout, hold.remaining())
    while True:
        hold.check()
        result = fetch()
        remaining = stop - time.monotonic()
        if not result["missing"] or remaining <= interval:
            return result
        time.sleep(interval)
