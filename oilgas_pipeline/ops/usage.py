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


def correlate(
    event,
    *,
    meters,
    spans,
    queries,
    messages,
    functions=(),
    services=(),
    prices=None,
    scope=None,
    verdict=None,
):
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
    service = index(services, "allocation_id")
    by_query = defaultdict(list)
    granular_functions = {}
    for row in functions:
        grain = tuple(row.get(k) for k in GRAINS["function"].split())
        if grain in granular_functions:
            if granular_functions[grain] != row:
                raise ValueError("conflicting AI function attribution")
            continue
        granular_functions[grain] = row
        by_query[row["query_id"]].append(row)
    ids = set()
    trace_ids = set()
    tools = []
    reasons = set()
    executions = event["executions"]
    costs = Counter()
    billed_queries = set()
    requests = {}
    planners = 0
    if scope is not None and (
        not scope.get("link")
        or event.get("link") != scope["link"]
        or any(
            not scope.get(k) or event.get(k) != scope[k]
            for k in (
                "principal",
                "role",
                "seal",
                "harness",
                "control",
                "serving",
                "model",
                "release",
            )
        )
    ):
        reasons.add("application binding")

    def charge(service, value):
        if value is None:
            reasons.add("unavailable attribution")
            return
        amount = D(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError("invalid attributed credits")
        costs[service] += amount

    def query_history(query, receipt, role, *, nested=False):
        row = history.get(query, {})
        if row.get("role_name") != role or row.get("execution_status") != "SUCCESS":
            reasons.add("query")
        if scope is not None:
            if (
                not receipt.get("tag_hash")
                or (
                    nested
                    and row.get("parent_query_id")
                    and row["parent_query_id"] != receipt.get("query")
                    and row.get("root_query_id") != receipt.get("query")
                )
                or (
                    row.get("tag_hash") != receipt["tag_hash"]
                    and not (
                        nested and row.get("tag_hash") is None and row.get("sql_hash")
                    )
                )
                or row.get("principal") != scope.get("service_principal")
                or not row.get("start_time")
                or not row.get("end_time")
                or not utc(scope["started_at"])
                <= utc(row["start_time"])
                <= utc(row["end_time"])
                <= utc(scope["finished_at"])
            ):
                reasons.add("query scope")
            if query not in billed_queries:
                charge("WAREHOUSE_METERING", row.get("credits_attributed_compute"))
                if row.get("credits_used_query_acceleration"):
                    charge(
                        "QUERY_ACCELERATION", row.get("credits_used_query_acceleration")
                    )
        billed_queries.add(query)
        return row

    if not executions:
        reasons.add("no execution")
    for receipt in executions:
        rid = receipt.get("request_id")
        qid = receipt.get("query")
        role = receipt.get("role") or event.get("role")
        parent = receipt.get("parent_request_id")
        if scope is not None:
            local = receipt.get("request")
            if (
                not rid
                and receipt.get("agent")
                and receipt.get("version") != "AI_COMPLETE"
            ):
                # DATA_AGENT_RUN can return no provider ID. Only the actual
                # CORTEX_AGENT_REQUEST span with the same client metadata can
                # identify it. Never use a local ID as a billing ID.
                recovered = {
                    s.get("request_id")
                    for s in spans
                    if s.get("event_name") == "CORTEX_AGENT_REQUEST"
                    and (s.get("client_metadata") or {}).get("request") == local
                    and s.get("principal") == scope.get("service_principal")
                    and s.get("principal_role") == role
                    and s.get("version_name") == receipt.get("version")
                    and s.get("agent_name") == receipt["agent"]
                    and s.get("query_id") == qid
                }
                if len(recovered) == 1:
                    rid = recovered.pop()
            if local in requests and not parent and receipt.get("thread_id"):
                reported = meter.get(rid, {}).get("parent_request_id")
                if reported and requests[local] == (reported, qid):
                    parent = reported
            same_parent = (
                local in requests and bool(parent) and requests[local] == (parent, qid)
            )
            if (
                not local
                or local in requests
                and not same_parent
                or not qid
                or not scope.get("service_principal")
                or receipt.get("service_principal") != scope["service_principal"]
                or any(
                    not receipt.get(k) or receipt[k] != scope.get(k)
                    for k in ("environment", "account", "release", "role", "model")
                )
            ):
                reasons.add("receipt scope")
            requests[local] = (rid, qid)
        if receipt.get("type") == "planning" or receipt.get("version") == "AI_COMPLETE":
            planners += 1
            if (
                not role
                or not qid
                or qid in billed_queries
                or receipt.get("version") != "AI_COMPLETE"
            ):
                reasons.add("planner identity")
                continue
            query_history(qid, receipt, role)
            bill = by_query.get(qid)
            if not bill or any(
                x.get("principal_role") != role
                or x.get("model_name") != receipt.get("model")
                or str(x.get("function_name", "")).upper()
                not in {"AI_COMPLETE", "COMPLETE"}
                for x in bill
            ):
                reasons.add("planner usage")
            else:
                charge("AI_FUNCTIONS", _total(bill, "credits"))
            continue
        if not rid or rid in ids or not role or not receipt.get("version"):
            reasons.add("identity")
            continue
        ids.add(rid)
        usage = meter.get(rid, {})
        if scope is not None:
            if (
                scope["versions"].get(receipt.get("agent")) != receipt["version"]
                or not usage.get("start_time")
                or not usage.get("end_time")
                or not utc(scope["started_at"])
                <= utc(usage["start_time"])
                <= utc(usage["end_time"])
                <= utc(scope["finished_at"])
            ):
                reasons.add("native version or time")
            try:
                reported_models = {
                    model
                    for (_, service_name, model) in granular([usage])
                    if service_name == "cortex_agents"
                }
                if reported_models != {receipt["model"]}:
                    reasons.add("native model")
            except (KeyError, ValueError, TypeError, ArithmeticError):
                reasons.add("native model")
        if (
            not usage
            or usage.get("role_name") != role
            or usage.get("agent_name") != receipt.get("agent")
            or not receipt.get("agent")
            or usage.get("agent_database_name")
            != "OILGAS_GOLD_" + str(receipt.get("environment"))
            or usage.get("agent_schema_name")
            != (
                "EXTERNAL_"
                if receipt.get("agent") == "EXTERNAL_TRAINING_AGENT"
                else "AI_"
            )
            + str(event.get("release"))
            or usage.get("parent_request_id") != parent
        ):
            reasons.add("usage")
        observed = [
            s for s in spans if rid in (s.get("request_id"), s.get("agent_request"))
        ]
        traces = {s.get("trace_id") for s in observed}
        if scope is not None:
            if any(s.get("principal") != scope["service_principal"] for s in observed):
                reasons.add("span principal")
            tool_ids = {
                (t.get("id"), t.get("native_name", t.get("name")))
                for t in receipt["tools"]
            }
            emitted = {
                (s["tool_id"], s.get("tool_name")) for s in observed if s.get("tool_id")
            }
            if len(tool_ids) != len(receipt["tools"]) or tool_ids != emitted:
                reasons.add("tool attribution")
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
        statements = {q["query"]: q for q in receipt.get("statements", [])}
        if statements and not actual:
            actual = set(statements)
        if scope is not None:
            if actual != set(statements) or len(statements) != len(
                receipt.get("statements", [])
            ):
                reasons.add("statement membership")
            for query, stmt in statements.items():
                row = history.get(query, {})
                if (
                    not stmt.get("sql")
                    or not stmt.get("rows")
                    or row.get("sql_hash") != stmt["sql"]
                    or row.get("rows_hash") != stmt["rows"]
                    or row.get("semantic_view") != stmt.get("view")
                    or query in billed_queries
                ):
                    reasons.add("statement binding")
        if reported != actual or any(
            s.get("status") not in ("SUCCESS", "success", "OK")
            for s in observed
            if s.get("sql_id")
        ):
            reasons.add("SQL proof")
        for query in reported | actual | ({qid} if qid else set()):
            query_history(query, receipt, role, nested=query in statements)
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
            timeout = (
                bool(scope)
                and scope.get("expected_timeout") is True
                and (
                    event.get("status") == receipt.get("status") == "TIMEOUT"
                    and receipt.get("agent") == "EXTERNAL_TRAINING_AGENT"
                    and tool.get("kind") == "mcp"
                    and tool.get("status") == "timeout"
                    and any(
                        s.get("tool_id") == tool.get("id")
                        and s.get("status") in ("TIMEOUT", "timeout")
                        for s in observed
                    )
                )
            )
            if not timeout and (tool.get("status") != "success" or tool.get("error")):
                reasons.add("tool")
            tools.append(tool["name"])
    if scope is not None and executions:
        for query in event.get("auxiliary", []):
            if query in billed_queries:
                reasons.add("reused query")
            query_history(query, executions[0], scope["role"])
        if set(history) != billed_queries or set(meter) != ids:
            reasons.add("unmatched accounting rows")
    if any(
        m.get("parent_request_id") in ids and key not in ids for key, m in meter.items()
    ):
        reasons.add("unmatched child")
    rows = [meter[i] for i in ids if i in meter]
    if (ids or not planners) and agents(rows)["state"] != "MATCHED":
        reasons.add("granularity")
    flat = granular(rows) if not reasons else {}
    if flat:
        charge("CORTEX_AGENTS", sum(sum(c.values()) for _, _, c in flat.values()))
    for row in service.values():
        if (
            row.get("request_id") not in ids
            or row.get("service_type")
            not in {"AI_SERVICES", "CORTEX_SEARCH", "AI_FUNCTIONS", "EXTERNAL_MCP"}
            or row.get("query_id") in billed_queries
        ):
            reasons.add("service grain")
        else:
            charge(row["service_type"], row.get("credits"))
    if scope is not None:
        required = set(scope.get("required_services", []))
        if not required <= set(costs):
            reasons.add("missing service costs")
    currency = None
    if prices is not None:
        if not set(costs) <= prices.keys():
            reasons.add("missing price")
        else:
            rates = {k: D(str(prices[k])) for k in costs}
            if any(not v.is_finite() or v < 0 for v in rates.values()):
                raise ValueError("invalid service price")
            currency = sum(costs[k] * rates[k] for k in costs)
    tokens = Counter()
    for _, counts, _ in flat.values():
        tokens.update(counts)
    return dict(
        request=event["request"],
        elapsed_ms=event["elapsed_ms"],
        tools=tools,
        trace_ids=sorted(trace_ids),
        missing=sorted(reasons),
        model_calls=len(flat) + planners if not reasons else None,
        provider_requests=sorted(ids),
        query_ids=sorted(billed_queries),
        allocation_ids=sorted(service),
        credits=sum(costs.values()) if costs and not reasons else None,
        currency_amount=currency if not reasons else None,
        service_credits=dict(costs),
        provider_tokens=dict(tokens),
        cache_classes=dict(
            sql_result=event.get("sql_result_cache"),
            discovery=event.get("discovery_cache"),
            application=event.get("application_cache"),
        ),
        fanout=len(ids),
        outcome=verdict if not reasons and verdict in {"PASS", "FAIL"} else "UNKNOWN",
        **{
            k: event.get(k)
            for k in (
                "release",
                "model",
                "agent",
                "intent",
                "principal",
                "started_at",
                "finished_at",
                "seal",
                "input_digest",
                "role",
            )
        },
    )


def verified_rates(sample, when):
    """Resolve the signed tariff mapping from actual UTC-day service rates."""
    day = utc(when).date().isoformat()
    source = sample["rate_rows"]
    billing = sample["rate_classes"]
    if set(billing) != set(sample["prices"]) or not billing:
        raise ValueError("missing billing classification")
    priced = {}
    for kind, service in billing.items():
        observed = {
            D(str(row["effective_rate"]))
            for row in source
            if row["currency"] == "USD"
            and row["date"] == day
            and row["service_type"] == service
            and row["rating_type"] == "COMPUTE"
        }
        if len(observed) != 1:
            raise ValueError("missing or conflicting rate")
        amount = observed.pop()
        if (
            not amount.is_finite()
            or amount <= 0
            or amount != D(str(sample["prices"][kind]))
        ):
            raise ValueError("unverified service price")
        priced[kind] = amount
    return priced


def matched_cache(pairs):
    """Paired observed cold/warm trials. A repeat is never proof of a cache hit."""
    output = {}
    used = set()
    groups = defaultdict(lambda: {"cold": [], "warm": []})
    for first, second in pairs:
        if any(
            not first.get(k) or first[k] != second.get(k)
            for k in (
                "release",
                "seal",
                "intent",
                "model",
                "principal",
                "role",
                "input_digest",
            )
        ) or utc(first["finished_at"]) > utc(second["started_at"]):
            raise ValueError("unmatched cache trials")
        group = (first["release"], first["intent"], first["model"])
        for phase, event in (("cold", first), ("warm", second)):
            ids = [event["request"], *event["provider_requests"], *event["query_ids"]]
            if used.intersection(ids) or len(set(ids)) != len(ids):
                raise ValueError("reused cache observation")
            used.update(ids)
            groups[group][phase].append(event)
    if not groups:
        raise ValueError("no matched observations")
    for group, phases in groups.items():
        output[group] = {}
        for phase, rows in phases.items():
            counts = [row["provider_tokens"] for row in rows]
            known = all(not r["missing"] for r in rows)
            tokens = {
                k: _total(counts, k) if known else None
                for k in ("input", "cache_read_input", "cache_write_input", "output")
            }
            classes = {
                k: dict(Counter(r["cache_classes"].get(k) or "UNKNOWN" for r in rows))
                for k in ("sql_result", "application", "discovery")
            }
            output[group][phase] = dict(
                performance(rows),
                tokens=tokens,
                cache=classes,
                fanout=sum(row["fanout"] for row in rows) if known else None,
            )
    return output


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
