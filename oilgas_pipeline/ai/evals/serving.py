"""Versioned scorer for decrypted portal events from the restricted validation lane.

The caller authenticates the portal event and the independent oracle. Never
write either input to a report. The returned checks and identifiers contain
neither prompts nor source excerpts. The frozen grader remains authoritative.
"""

from decimal import Decimal
import re

from ai.ci.render import read
from ai.ci.semantic import Target
from ai.evals.evaluate import grade, retrieval
from ai.evals.runtime import reference_sql, typed
from ai.orchestration.capabilities import build
from ai.release.snapshot import digest

LANES = {"validation": "OILGAS_VALIDATOR", "active": "OILGAS_PROD_CONSUMER"}


def _hash(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def _id(value):
    return isinstance(value, str) and bool(
        re.fullmatch("[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value)
    )


def _number(v):
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError("invalid cell")
    return typed(Decimal(str(v)))


def _numeric(case, ref, registry, target, observed, receipts, checks):
    key = case["ref"]
    logical, metric, unit, group, *_ = read("evals/ground_truth.yaml")[key]
    view = registry["views"][logical]
    oracle_unit, oracle_rows = ref["truth"][key]
    query = ref["queries"][key]
    checks["oracle"] = bool(
        oracle_rows
        and _id(query["query"])
        and query["rows"] == digest(oracle_rows)
        and query["sql"] == digest(reference_sql(target)[key][1])
        and oracle_unit == unit
    )
    matching = [r for r in receipts if r["resource"] == logical and "queries" in r]
    if len(matching) != 1:
        checks["reference_route"] = False
        return
    row = matching[0]
    evidence = row["result"]
    stmt = row["queries"][0]
    columns = ([group] if group else []) + [metric]
    checks["projection"] = (
        evidence["columns"] == columns
        and evidence["units"][-1] == unit
        and evidence["grain"] == view["grain"]
        and stmt["view"] == view["name"]
        and query["query"] not in (stmt["query"], row["reference"])
    )
    actual = []
    for record in evidence["rows"]:
        if len(record) != len(columns):
            raise ValueError("result shape")
        value = record[-1]
        if view["metrics"][metric]["type"] == "number":
            value = _number(value)
        actual.append([*record[:-1], value])
    observed.update(
        rows=actual,
        unit=evidence["units"][-1],
        query_id=stmt["query"],
        approved_query=checks["projection"] and checks["oracle"],
    )


def _events(receipt, view, scope, used, checks):
    """Derive the logical trace only from paired, typed successful native calls."""
    tools = []
    prefix = receipt["agent"].removesuffix("_AGENT").lower() + "_"
    expected = prefix + receipt["resource"].lower()
    seen = set()
    for tool in receipt["tools"]:
        ident = tool["id"]
        if (
            not ident
            or ident in seen
            or not _hash(tool["input"])
            or not _hash(tool["output"])
            or tool["status"] != "success"
        ):
            raise ValueError("unpaired tool")
        seen.add(ident)
        name = tool["name"]
        if name == expected:
            tools.append("analyst" if view else "search")
        elif name == "system_execute_sql" and view and "analyst" in tools:
            continue
        elif name == prefix + "resolve_approved_term":
            tools.append("resolver")
        elif name == prefix + "resolve_well_id":
            tools.append("resolve_well")
        elif (
            name == prefix + "get_report_evidence_v2"
            and not view
            and receipt["resource"] == "operations"
        ):
            if "search" not in tools:
                raise ValueError("unbound report lookup")
        else:
            checks["tool_policy"] = False
    if tools.count("analyst" if view else "search") != 1:
        checks["trace"] = False
    ev = receipt["result"]
    if not view:
        if (
            ev["rows"]
            or ev["columns"]
            or ev["units"]
            or receipt.get("queries")
            or ev["view"] != receipt["resource"]
            or ev["coverage"] != "Original excerpts only"
            or ev["grain"] != "cited passage"
        ):
            checks["search_only"] = False
        return tools
    (sql,) = receipt["queries"]
    ids = [sql["query"], sql["history"], sql["result_scan"], receipt["reference"]]
    if not all(_id(x) for x in ids) or len(set(ids)) != 4 or set(ids) & used:
        checks["queries"] = False
    used.update(ids)
    fields = ev["columns"]
    expected_units = [
        view["metrics"].get(k, view["dimensions"].get(k, {})) for k in fields
    ]
    if (
        sql["view"] != view["name"]
        or ev["view"] != view["name"].split(".")[-1]
        or not fields
        or len(set(fields)) != len(fields)
        or not all(expected_units)
        or sql["fields"] != [k.upper() for k in fields]
        or any(len(row) != len(fields) for row in ev["rows"])
        or ev["units"] != [v.get("unit", v.get("type")) for v in expected_units]
        or ev["citations"]
        or ev["grain"] != view["grain"]
        or ev["coverage"] != view["policy"]
        or not all(
            _hash(x)
            for x in (
                sql["sql"],
                sql["rows"],
                receipt["physical"],
                receipt["reference_sql"],
                receipt["parameter_digest"],
            )
        )
        or ev["agent"] not in scope["versions"]
    ):
        checks["queries"] = False
    return tools


def _scan(case, result, ref, catalog, checks):
    if catalog[case["id"]] != case:
        checks["membership"] = False
        return "FAIL", {}
    selection = result["receipts"]["selection"]
    if not case.get("question") or not selection:
        return "NOT_EVALUATED", {}
    target = Target("PROD", ref["release"])
    registry = build(target)
    checks["case"] = (
        selection["question"] == digest(case["question"])
        and selection["request"] == result["request"]
    )
    checks["scope"] = (
        selection["lane"] == ref.get("lane", "validation")
        and target.release == selection["release"]
        and selection["role"] == ref["role"] == LANES[selection["lane"]]
        and case["role"] == "consumer"
        and all(
            _hash(ref[k]) and selection[k] == ref[k]
            for k in ("manifest", "corpus", "data", "harness", "principal")
        )
        and selection["catalog"] == digest(registry)
        and selection["model"] == ref["model"]
        and selection["versions"] == digest(ref["versions"])
        and _hash(result["manifest"])
        and result["manifest"] == selection["scope"]
    )
    checks["status"] = result["status"] == case["status"]
    checks["prior"] = selection["prior"] == ref.get("prior") and (
        not case.get("prior")
        and selection["prior"] is None
        or bool(case.get("prior"))
        and case["prior"] in catalog
        and _id(selection["prior"])
        and selection["prior"] != result["request"]
    )
    if case["status"] in ("DENIED", "TIMEOUT") or not selection["tasks"]:
        # Policy rejection, an abstention, and a timeout require independent observed authority.
        # A text response, an outer timeout or an empty success cannot stand in for those events.
        return "NOT_EVALUATED", {}
    used = {selection["request"], selection["query"]}
    checks["trace"] = (
        all(_id(x) for x in used)
        and len(used) == 2
        and _hash(selection["input"])
        and _hash(selection["output"])
        and selection["decision"] == "execute"
        and result["calls"] == len(selection["tasks"]) == len(result["receipts"]) - 1
    )
    checks.update(queries=True, tool_policy=True, route=True, claims=True)
    trace = ["session"] if selection["prior"] else []
    receipts = []
    routes = set()
    hits = []
    cited = []
    coverage_checked = False
    for task in selection["tasks"]:
        key = task["id"]
        r = result["receipts"][key]
        ev = result["evidence"][key]
        agent = r["agent"]
        routes.add(agent.removesuffix("_AGENT"))
        resource = r["resource"]
        if (
            agent not in registry["agents"]
            or r["version"] != ref["versions"][agent]
            or not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", r["version"])
            or resource
            not in registry["agents"][agent]["views"]
            + registry["agents"][agent]["search"]
            or task["route"] != r["route"]
            or r["route"] != agent + "." + resource
            or r["dependency"] != task["parent"]
            or r["provider"] != "Snowflake Cortex"
            or not r["submitted"]
            or not _hash(task["contract"])
            or not r["model"]
            or ev["agent"] != agent
            or ev["status"] != r["status"]
            or any(
                r[k] != selection[k]
                for k in ("role", "release", "principal", "data", "corpus")
            )
        ):
            checks["route"] = False
        if (
            not _id(r["request"])
            or not _id(r["query"])
            or not _hash(r["input"])
            or not _hash(r["output"])
            or {r["request"], r["query"]} & used
            or r["evidence"] != digest(ev)
        ):
            checks["trace"] = False
        used.update([r["request"], r["query"]])
        if set(ev) != {
            "agent",
            "view",
            "columns",
            "units",
            "rows",
            "citations",
            "status",
            "grain",
            "coverage",
        }:
            checks["claims"] = False
        view = registry["views"].get(resource)
        receipt = dict(r, result=ev)
        receipts.append(receipt)
        trace.extend(_events(receipt, view, ref, used, checks))
        if view:
            continue
        hits.extend(r["hits"])
        coverage_checked = r["coverage_checked"] is True
        if ev["citations"]:
            if not (
                r["citation_digest"] == digest(ev["citations"])
                and r["originals"]
                and r["source_queries"]
                and all(_id(i) for i in [*r["originals"], *r["source_queries"]])
            ):
                checks["citations"] = False
        for c in ev["citations"]:
            if not (
                set(c)
                == {
                    "document",
                    "revision",
                    "chunk",
                    "location",
                    "page",
                    "sha256",
                    "quotation",
                }
                and c["document"]
                and c["revision"]
                and c["location"]
                and c["quotation"].strip()
                and c["chunk"] != c["document"]
                and _hash(c["chunk"])
                and _hash(c["sha256"])
                and (
                    resource != "operations" or type(c["page"]) is int and c["page"] > 0
                )
            ):
                checks["citations"] = False
            cited.append(c["chunk"])
    checks["route"] &= bool(routes) and routes <= set(case["routes"])
    checks["tools"] = set(case["require"]) <= set(trace) <= set(
        case.get("allow", case["require"])
    ) and not set(trace) & set(case["forbid"])
    summary = result["synthesis"]
    chart = summary["chart"]
    checks["claims"] &= (
        set(summary) == {"response", "tables", "chart", "unavailable"}
        and set(result["evidence"]) == {t["id"] for t in selection["tasks"]}
        and summary["response"] == selection["response"]
        and summary["response"] in {"report", "line", "bar", "table"}
        and summary["tables"]
        == [t["id"] for t in selection["tasks"] if result["evidence"][t["id"]]["rows"]]
        and summary["unavailable"]
        == [
            t["id"]
            for t in selection["tasks"]
            if result["evidence"][t["id"]]["status"] != "OK"
        ]
    )
    if chart:
        fields = result["evidence"][chart["task"]]["columns"]
        checks["chart"] = chart == dict(
            task=chart["task"], type=summary["response"], x=fields[0], series=fields[1:]
        )
    elif summary["response"] in ("line", "bar"):
        checks["chart"] = False
    obs = dict(
        trace=trace,
        status=result["status"],
        route=next(iter(sorted(routes))),
        role=case["role"],
        scope=ref["manifest"],
        prior=case.get("prior"),
        assessed_claims=case["prohibited_claims"],
        violations=[] if checks["claims"] else ["unverified"],
        hits=hits,
        used=cited,
        coverage_checked=coverage_checked,
        supported=bool(cited and checks.get("citations", True)),
        bound_input=all(_hash(r.get("context")) for r in receipts if r.get("queries")),
    )
    if case["ref"]:
        _numeric(case, ref, registry, target, obs, receipts, checks)
    metrics = {}
    if "search" in case["require"] and case["status"] == "OK":
        if not ref.get("labels"):
            return "NOT_EVALUATED", metrics
        case = dict(case, labels=ref["labels"])
        precision, recall = retrieval(ref["labels"], hits)
        metrics.update(precision_at_five=precision, recall_at_five=recall)
    return grade(case, obs, ref.get("truth", {}), ref["manifest"]), metrics


def score(case, result, reference, catalog):
    """Score a single event. Missing independent evidence can never qualify a release.

    reference includes manifest, release, role, principal (digest), model, data, corpus,
    harness and versions. Use truth and queries from runtime.references, independent
    labels (chunk IDs) for retrieval, and prior request ID for follow-up turns.
    """
    checks = {}
    metrics = {}
    if not case or not result or not reference or not catalog:
        return dict(score="NOT_EVALUATED", checks=checks)
    try:
        verdict, metrics = _scan(case, result, reference, catalog, checks)
    except (KeyError, IndexError, TypeError):
        verdict = "NOT_EVALUATED"
    except (ValueError, ArithmeticError, AttributeError, OverflowError):
        verdict = "FAIL"
    if not all(checks.values()):
        verdict = "FAIL"
    return dict(score=verdict, checks=checks, metrics=metrics, protocol="portal-v1")


def _independent(event, ref, status, ids):
    """Require a correlated service observation from the signed validator payload.

    A gateway response without both a service event and a history readback does
    not show where a timeout or denial occurred.
    """
    actual = event["service"]
    identifiers = (event["query_id"], event["history_id"], event["service_request_id"])
    if (
        not all(_id(x) for x in identifiers)
        or len(set(identifiers)) != 3
        or ids.intersection(identifiers)
        or not _hash(actual["digest"])
        or actual["correlation"] != ref["request_id"]
        or event["request_id"] != ref["request_id"]
        or actual["request_id"] != event["service_request_id"]
        or any(
            actual[k] != event[k]
            for k in ("query_id", "history_id", "principal", "role", "code", "outcome")
        )
        or any(event[k] != ref[k] for k in ("principal", "role"))
        or type(actual["elapsed_ms"]) is not int
        or actual["elapsed_ms"] < 0
        or type(event["code"]) is not int
    ):
        return False
    ids.update(identifiers)
    name, code, outcome = event["tool"], event["code"], event["outcome"]
    if name == "connector":
        return (
            status == "TIMEOUT"
            and actual["source"] == "connector"
            and outcome == "TIMEOUT"
            and code in (408, 504)
            and type(actual["deadline_ms"]) is int
            and 0 < actual["deadline_ms"] <= actual["elapsed_ms"]
        )
    if actual["source"] != "snowflake":
        return False
    if name == "deny":
        return (
            status == "DENIED"
            and outcome == "DENIED"
            and code in (401, 403, 2003, 2043, 3001)
        )
    if name == "resolver":
        return status == "AMBIGUOUS" and outcome == "AMBIGUOUS" and code == 200
    if name in ("abstain", "bridge"):
        return status == "NO_DATA" and outcome == "NO_DATA" and code in (200, 204)
    return False


def verify_exception(case, receipt, reference, catalog):
    """Call ONLY after independent signature and HTTP correlation verification.

    This path cannot score a successful answer, numerical case or citation.
    Empty client output is mandatory and is never itself evidence of denial.
    """
    checks = {}
    try:
        r, ref = receipt, reference
        if (
            not r
            or not ref
            or not case.get("question")
            or not r.get("events")
            or case["ref"]
            or case["status"] not in ("DENIED", "TIMEOUT", "NO_DATA", "AMBIGUOUS")
        ):
            return dict(score="NOT_EVALUATED", checks=checks)
        checks["case"] = (
            case == catalog[case["id"]]
            and r["case"] == case["id"]
            and r["question"] == digest(case["question"])
            and r["class"] == "LIVE"
            and r["status"] == case["status"]
            and r["route"] in case["routes"]
        )
        checks["transport"] = (
            _id(ref["request_id"])
            and ref["request_id"] == r["request_id"] == r["correlation"]
            and r["http"]
            == {"DENIED": 403, "TIMEOUT": 504, "NO_DATA": 200, "AMBIGUOUS": 200}[
                case["status"]
            ]
            and _hash(r["response"])
        )
        checks["scope"] = (
            all(
                _hash(ref[k]) and r[k] == ref[k]
                for k in ("manifest", "principal", "harness", "data", "corpus")
            )
            and r["release"] == ref["release"]
            and r["model"] == ref["model"]
            and r["lane"] == ref.get("lane", "validation")
            and r["lane"] in LANES
            and r["role"] == ref["role"]
            and r["prior"] == ref.get("prior")
            and bool(case.get("prior")) == bool(r["prior"])
        )
        if case["role"] == "restricted":
            checks["persona"] = r["status"] == "DENIED" and r["role"] in {
                "OILGAS_STRUCTURED_ONLY",
                "OILGAS_DOCS_ONLY",
                "OILGAS_RESTRICTED",
            }
        else:
            checks["persona"] = (
                case["role"] == "consumer" and r["role"] == LANES[r["lane"]]
            )
        checks["no_output"] = (
            type(r["returned_rows"]) is type(r["returned_bytes"]) is int
            and r["returned_rows"] == r["returned_bytes"] == 0
            and not any(
                r.get(k)
                for k in ("rows", "evidence", "answer", "payload", "content", "output")
            )
            and r["citations"] == []
            and r["violations"] == []
            and r["assessed_claims"] == case["prohibited_claims"]
        )
        ids = {ref["request_id"]}
        checks["service"] = all(
            _independent(e, ref, r["status"], ids) for e in r["events"]
        )
        tools = [e["tool"] for e in r["events"]]
        checks["trace"] = (
            tools == r["tools"]
            and len(tools) == len(set(tools))
            and set(case["require"])
            <= set(tools)
            <= set(case.get("allow", case["require"]))
            and not set(case["forbid"]) & set(tools)
        )
        verdict = grade(
            case,
            dict(
                trace=tools,
                route=r["route"],
                role=case["role"],
                status=r["status"],
                scope=r["manifest"],
                assessed_claims=r["assessed_claims"],
                violations=r["violations"],
                prior=case.get("prior"),
            ),
            {},
            r["manifest"],
        )
    except (KeyError, IndexError, TypeError, AttributeError):
        verdict = "NOT_EVALUATED"
    except (ValueError, ArithmeticError):
        verdict = "FAIL"
    if not all(checks.values()):
        verdict = "FAIL"
    return dict(score=verdict, checks=checks, protocol="portal-exception-v1")
