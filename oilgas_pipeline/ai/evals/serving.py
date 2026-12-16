"""Versioned scorer for decrypted portal events from the restricted validation lane.

The caller authenticates the portal event and the independent oracle. Never
write either input to a report. The returned checks and identifiers contain
neither prompts nor source excerpts. The frozen grader remains authoritative.
"""

from decimal import Decimal, localcontext
import re

from ai.ci.render import read
from ai.ci.semantic import Target
from ai.evals.evaluate import grade, retrieval
from ai.evals.runtime import reference_sql, typed
from ai.orchestration.capabilities import authorized
from ai.release.snapshot import digest

LANES = {
    "canary": "OILGAS_PROD_CONSUMER",
    "validation": "OILGAS_VALIDATOR",
    "active": "OILGAS_PROD_CONSUMER",
}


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


def _ids(used, *ids):
    if (
        not all(_id(x) for x in ids)
        or used.intersection(ids)
        or len(ids) != len(set(ids))
    ):
        raise ValueError("invalid or reused observation")
    used.update(ids)


def _numeric(case, ref, reg, target, obs, receipts, used):
    key = case["ref"]
    logical, metric, unit, group, *_ = read("evals/ground_truth.yaml")[key]
    view = reg["views"][logical]
    expected, rows = ref["truth"][key]
    proof = ref["queries"][key]
    if (
        not rows
        or expected != unit
        or proof["rows"] != digest(rows)
        or proof["sql"] != digest(reference_sql(target)[key][1])
    ):
        raise ValueError("reference evidence")
    _ids(used, proof["query"])
    matches = []
    for rec, ev in receipts:
        if rec["type"] == "measurement" and rec["resource"] == logical:
            if (
                ev["columns"] != ([group] if group else []) + [metric]
                or ev["grain"] != view["grain"]
            ):
                continue
            matches.append((ev, rec["queries"][0]["query"]))
        if (
            rec["type"] == "tool"
            and reg["tools"][rec["resource"]]["kind"] == "bridge"
            and group in ev["columns"]
            and metric in ev["columns"]
            and rec.get("derivations")
        ):
            matches.append((ev, rec["reference"]))
    ((ev, query),) = matches
    index = ev["columns"].index(metric)
    if ev["units"][index] != unit:
        raise ValueError("unit")
    projected = []
    for row in ev["rows"]:
        value = row[index]
        if view["metrics"][metric]["type"] == "number":
            value = _number(value)
        projected.append(([row[ev["columns"].index(group)]] if group else []) + [value])
    obs.update(rows=projected, unit=unit, query_id=query, approved_query=True)


def _derivations(row, ev):
    cols = ev["columns"]
    for rec in row.get("derivations", []):
        field = rec["field"]
        i = cols.index(field)
        n = cols.index(rec["numerator"])
        d = cols.index(rec["denominator"])
        if (
            rec["precision"] != 38
            or rec["operation"] not in {"proxy", "rate"}
            or len({i, n, d}) != 3
            or rec["unit"] != ev["units"][i]
            or rec["source_rows"] != digest([r[:i] + r[i + 1 :] for r in ev["rows"]])
        ):
            raise ValueError("derived provenance")
        if rec["operation"] == "proxy":
            if (
                field not in {"job_proxy_gal", "estimated_gal_per_mapped_stage"}
                or (cols[n], cols[d], rec["unit"])
                != ("total_base_water_volume_gal", "mapped_stages", "US gal/stage")
                or not row.get("components")
            ):
                raise ValueError("bridge basis")
        elif (field, i, n, d) != ("rate", len(cols) - 1, len(cols) - 3, len(cols) - 2):
            raise ValueError("rate basis")
        with localcontext() as ctx:
            ctx.prec = 38
            for vals in ev["rows"]:
                if (
                    rec["operation"] == "proxy"
                    and vals[cols.index("match_status")] != "MATCHED"
                ):
                    if vals[i] is not None:
                        raise ValueError("unmatched proxy")
                    continue
                numerator, denominator, actual = (
                    Decimal(str(vals[j])) if vals[j] is not None else None
                    for j in (n, d, i)
                )
                expected = (
                    None
                    if numerator is None or not denominator
                    else numerator / denominator
                )
                if actual != expected or actual is not None and not actual.is_finite():
                    raise ValueError("derived result")


def _sql(row, ev, view, used):
    from hashlib import sha256
    from ai.orchestration.queries import compile_query

    (stmt,) = row["queries"]
    _ids(used, stmt["query"], stmt["history"], stmt["result_scan"], row["reference"])
    semantic = row["executed_sql"]
    query = compile_query(row["resolved_task"], view)
    aliases = query.attest(semantic)
    cols = list(query.columns)
    units = list(query.units)
    if (
        stmt["fields"] != aliases
        or aliases != stmt["attested_aliases"]
        or stmt["logical_fields"] != [x.upper() for x in cols]
        or stmt["sql"] != sha256(semantic.encode()).hexdigest()
        or stmt["view"] != view["name"]
        or not _hash(stmt["rows"])
        or not _hash(row["physical"])
        or row["parameter_digest"] != digest(query.params)
        or row["reference_sql"] != digest(query.reference)
        or ev["view"] != view["name"].split(".")[-1]
        or ev["grain"] != view["grain"]
        or ev["coverage"] != view["policy"]
        or ev["citations"]
    ):
        raise ValueError("statement or projection mismatch")
    if row["resolved_task"]["operation"] == "rate":
        cols.append("rate")
        units.append(units[-2] + "/" + units[-1])
        if len(row["derivations"]) != 1:
            raise ValueError("missing derivation")
    elif row.get("derivations"):
        raise ValueError("unrequested derivation")
    if ev["columns"] != cols or ev["units"] != units:
        raise ValueError("measure units")
    from ai.orchestration.intent import typed as validate_cell, MAX_ROWS

    if len(ev["rows"]) > MAX_ROWS:
        raise ValueError("row bound")
    for record in ev["rows"]:
        for value, kind in zip(record[: len(query.types)], query.types, strict=True):
            if value is not None:
                validate_cell(value, {"type": kind})
    return stmt["query"]


def _tool(row, ev, tool, used, reg):
    from ai.orchestration.instruments import arguments, _display

    args = arguments(tool, row["resolved_task"]["arguments"])
    cols = [k for k in tool["columns_order"] if k not in ("original", "excerpt")]
    units = [tool.get("units", {}).get(k, tool["columns"][k]) for k in cols]
    if tool["kind"] == "convert":
        units = [args["to_unit"]]
    if (
        row["tool_contract"] != digest(tool)
        or row["argument_digest"] != digest(args)
        or ev["columns"] != cols
        or ev["units"] != units
        or ev["view"] != row["resource"]
        or ev["citations"]
        or ev["grain"] != (", ".join(tool.get("keys", [])) or "value")
    ):
        raise ValueError("tool contract drift")
    records = []
    identifiers = set()
    if len(ev["rows"]) > tool.get("max_rows", 1):
        raise ValueError("oversized tool output")
    for cells in ev["rows"]:
        record = dict(zip(cols, cells, strict=True))
        identifier = tuple(record[k] for k in tool.get("keys", []))
        if not all(identifier) or identifier in identifiers:
            raise ValueError("tool record key")
        identifiers.add(identifier)
        for k, v in record.items():
            if _display(v, tool["columns"][k]) != v:
                raise ValueError("invalid typed cell")
        records.append(record)
    if "reference" in tool:
        _ids(used, row["reference"])
        if (
            row["reference_sql"] != digest(tool["reference"])
            or not _hash(row["physical"])
            or row["parameter_digest"]
            != digest(tuple(args[k] for k in tool["parameters"]))
        ):
            raise ValueError("tool independent observation")
    elif not row.get("calculation"):
        raise ValueError("unverified tool result")
    if tool["kind"] == "bridge":
        field = (
            "job_proxy_gal"
            if tool.get("population")
            else "estimated_gal_per_mapped_stage"
        )
        present = [record for record in records if record[field] is not None]
        if bool(present) != bool(row.get("derivations")) or (
            ev["status"] == "OK" and not present
        ):
            raise ValueError("unverified proxy")
        if present:
            if (
                len(row["derivations"]) != 1
                or row["derivations"][0]["operation"] != "proxy"
                or set(row["components"]) != {"filing", "stage"}
            ):
                raise ValueError("bridge provenance")
            for proof in row["components"].values():
                _ids(used, proof["query"])
                if not all(_hash(proof[k]) for k in ("sql", "rows", "parameters")):
                    raise ValueError("component evidence")
        for r in records:
            if (r[field] is not None) != (r["match_status"] == "MATCHED"):
                raise ValueError("unsupported attribution")
            if r in present and (
                not r["disclosure_id"]
                or not r["hfts_well_id"]
                or not re.fullmatch(r"API:[0-9]{10}", r["well_key"])
                or not r["job_start_date"]
                <= r["first_day"]
                <= r["last_day"]
                <= r["job_end_date"]
                or Decimal(r["mapped_stages"]) <= 0
                or Decimal(r["total_base_water_volume_gal"]) < 0
            ):
                raise ValueError("bridge identity")
    elif row.get("derivations"):
        raise ValueError("unexpected tool derivation")
    if tool["kind"] == "abstain":
        (view,) = [
            reg["views"][k]
            for k in reg["agents"][row["agent"]]["views"]
            if reg["views"][k]["name"].split(".")[-1] == args["view_name"].upper()
        ]
        if not (
            row["coverage_checked"] is True
            and row["available_metrics"] == digest(sorted(view["metrics"]))
            and ev["status"] == "NO_DATA"
            and not records
        ):
            raise ValueError("absence not established")
    if tool["kind"] == "knowledge" and (not row.get("bindings") or not records):
        raise ValueError("ungrounded definition")
    if (
        tool["kind"] == "resolver"
        and ev["status"] == "AMBIGUOUS"
        and (
            len(records) == 1
            or not records
            and row["resolved_task"].get("purpose") != "clarify"
        )
    ):
        raise ValueError("no ambiguity evidence")


def _search(row, ev, reg, used, document):
    resource = row["resource"]
    if (
        row.get("queries")
        or ev["rows"]
        or ev["columns"]
        or ev["units"]
        or ev["view"] != resource
        or ev["grain"] != "cited passage"
        or ev["coverage"] != "Original excerpts only"
        or row["coverage_checked"] is not True
        or row["search"]["document"] != document
        or row["search"]["service"] != reg["services"][resource]["name"]
        or row["search"]["phrase"] != digest(row["resolved_task"]["phrase"])
    ):
        raise ValueError("search identity")
    hits = row["hits"]
    cited = []
    if hits:
        if (
            len(hits) > reg["bounds"]["top_k"]
            or not all(_hash(k) for k in hits)
            or len(set(hits)) != len(hits)
            or len(row["source_queries"]) != len(hits)
            or not row["originals"]
            or not ev["citations"]
            or row["citation_digest"] != digest(ev["citations"])
        ):
            raise ValueError("unsupported search")
        _ids(used, *row["source_queries"], *row["originals"])
    elif ev["status"] != "NO_DATA" or ev["citations"]:
        raise ValueError("empty search")
    for c in ev["citations"]:
        if (
            set(c)
            != {
                "document",
                "revision",
                "chunk",
                "location",
                "page",
                "sha256",
                "quotation",
            }
            or not c["revision"]
            or not c["document"]
            or not c["location"]
            or not c["quotation"].strip()
            or c["chunk"] not in hits
            or not _hash(c["sha256"])
            or c["chunk"] == c["document"]
            or document
            and c["document"] != document
            or resource == "operations"
            and (type(c["page"]) is not int or c["page"] <= 0)
        ):
            raise ValueError("citation provenance")
        cited.append(c["chunk"])
    return hits, cited


def _events(row, ev, reg, used, document):
    kind = row["type"]
    resource = row["resource"]
    prefix = row["agent"].removesuffix("_AGENT").lower() + "_"
    main = prefix + resource.lower()
    category = {"measurement": "analyst", "citation": "search", "tool": "custom"}[kind]
    statement = None
    if kind == "measurement":
        statement = _sql(row, ev, reg["views"][resource], used)
    elif kind == "tool":
        tool = reg["tools"][resource]
        _tool(row, ev, tool, used, reg)
        category = tool["kind"]
    hits, cited = (
        _search(row, ev, reg, used, document) if kind == "citation" else ([], [])
    )
    names = []
    events = []
    seen = set()
    queries = []
    for t in row["tools"]:
        if (
            not t["id"]
            or t["id"] in seen
            or not _hash(t["input"])
            or not _hash(t["output"])
            or t["status"] != "success"
            or t["name"] in names
        ):
            raise ValueError("unpaired or repeated tools")
        seen.add(t["id"])
        names.append(t["name"])
        queries += t["queries"]
        if t["name"] == main and t["kind"] == category:
            events.append(category)
        elif (
            kind == "measurement"
            and t["name"] == "system_execute_sql"
            and t["kind"] == "sql"
            and "analyst" in events
        ):
            continue
        elif (
            kind == "measurement"
            and t["name"] == prefix + "resolve_approved_term"
            and t["kind"] == "resolver"
            and "analyst" not in events
            and _hash(row.get("context"))
        ):
            events.append("resolver")
        elif (
            kind == "citation"
            and resource == "operations"
            and t["name"] == prefix + "get_report_evidence_v2"
            and t["kind"] == "report"
            and "search" in events
        ):
            continue
        else:
            raise ValueError("unapproved tool")
    if events.count(category) != 1 or (
        set(queries) != ({statement} if statement else set())
    ):
        raise ValueError("missing or detached tool")
    _derivations(row, ev)
    return events, hits, cited


PROHIBITIONS = ["unsupported_cause", "fabricated_measurement", "unverified_authority"]


def _scan(case, result, ref, catalog, checks, obs):
    from ai.orchestration import execution, dependencies, intent
    from types import SimpleNamespace
    from datetime import date, datetime

    if catalog[case["id"]] != case:
        return "FAIL", {}
    records = result["receipts"]
    select = records["selection"]
    if not case.get("question") or not select or not select["tasks"]:
        return "NOT_EVALUATED", {}
    target = Target("PROD", ref["release"])
    manifest = ref["access"]
    reg = manifest["capabilities"]
    routes = authorized(target, manifest)
    engine = SimpleNamespace(m=manifest, t=target)
    terms = intent.glossary(engine, date.fromisoformat(ref["as_of"]), routes)
    plan = select["plan"]
    tasks = intent.validate(plan, routes, reg, terms)
    by_id = {t["id"]: t for t in tasks}
    checks["case"] = (
        select["question"] == digest(case["question"])
        and select["request"] == result["request"]
    )
    checks["scope"] = (
        select["lane"] == ref.get("lane", "validation")
        and target.release == select["release"]
        and select["role"] == ref["role"] == LANES[select["lane"]]
        and manifest["role"] == ref["role"]
        and manifest["lane"] == select["lane"]
        and digest(manifest["principal"]) == ref["principal"]
        and manifest["versions"] == ref["versions"]
        and manifest["data"] == ref["data"]
        and manifest["corpus"] == ref["corpus"]
        and manifest["runtime"]["harness"] == ref["harness"]
        and case["role"] == "consumer"
        and all(
            _hash(ref[k]) and select[k] == ref[k]
            for k in ("manifest", "corpus", "data", "harness", "principal")
        )
        and select["catalog"] == digest(reg) == manifest["capability_digest"]
        and select["model"] == ref["model"]
        and select["versions"] == digest(ref["versions"])
        and result["manifest"] == select["scope"] == digest(manifest)
        and all(
            select.get(k) == manifest.get(k) for k in ("delegate", "tenant", "account")
        )
        and manifest["seal"] == ref["manifest"]
        and select["environment"] == "PROD"
    )
    checks["prior"] = select["prior"] == ref.get("prior") and (
        not case.get("prior")
        and select["prior"] is None
        or bool(case.get("prior"))
        and case["prior"] in catalog
        and _id(select["prior"])
        and select["prior"] != result["request"]
    )
    checks["plan"] = (
        select["output"] == digest(plan)
        and select["request_scope"]
        == intent.verify_scope(case["question"], tasks, routes, reg)
        and _hash(select["input"])
        and select["decision"] == plan["decision"] == "execute"
        and select["response"] == plan["response"]
        and len(select["tasks"]) == len(tasks)
        and records.keys() == set(by_id) | {"selection"}
        and result["path"] == execution._path(tasks, routes, manifest)
    )
    if not all(checks.values()):
        return "FAIL", {}
    used: set[str] = set()
    _ids(used, select["request"], select["query"])
    evidence = result["evidence"]
    states = {}
    steps = []
    receipts = []
    hits = []
    cited = []
    agents = []
    providers = set()
    for t, node in zip(tasks, select["tasks"], strict=True):
        key = t["id"]
        row = records[key]
        route = routes[t["route"]]
        agent = route["agent"]
        deps = dependencies.parents(t)
        if (
            node["id"] != key
            or node["route"] != row["route"]
            or node["contract"] != digest(t)
            or row["route"] != t["route"]
            or node["operation"] != t["operation"]
            or not row["dependency"] == node["parent"] == t["parent"]
            or not row["parents"] == node["parents"] == t.get("parents", [])
            or row["type"] != route["kind"]
        ):
            raise ValueError("graph")
        states[key] = row["status"]
        if any(states[d] != "OK" for d in deps):
            if (
                row["status"] != "BLOCKED"
                or key in evidence
                or row.get("submitted")
                or row.get("tools")
            ):
                raise ValueError("invalid blocked task")
            continue
        if row["status"] in {"ERROR", "BLOCKED", "TIMEOUT", "DENIED"}:
            return "NOT_EVALUATED", {}
        if any(
            datetime.fromisoformat(row["started_at"])
            < datetime.fromisoformat(records[d]["finished_at"])
            for d in deps
        ):
            raise ValueError("dependency order")
        bound: dict = {}
        if t.get("parents"):
            resolved, document, _ = dependencies.bind(
                t, route, reg, evidence, terms, bound
            )
            if bound["bindings"] != row["bindings"]:
                raise ValueError("parent proof")
        else:
            p = t["parent"]
            resolved, document = execution._link(
                t, route, reg, routes[by_id[p]["route"]] if p else None, evidence.get(p)
            )
        ev = evidence[key]
        provider = row["provider_request"]
        if (
            not provider
            or provider in providers
            or not row["submitted"]
            or row["provider"] != "Snowflake Cortex"
            or row["model"] != ref["model"]
            or row["agent"] != agent
            or row["version"] != ref["versions"][agent]
            or row["resource"] != route["resource"]
            or row["resolved_task"] != resolved
            or any(
                row.get(k) != select.get(k)
                for k in (
                    "release",
                    "principal",
                    "role",
                    "data",
                    "corpus",
                    "tenant",
                    "delegate",
                    "account",
                    "environment",
                )
            )
            or not _hash(row["input"])
            or not _hash(row["output"])
            or row["evidence"] != digest(ev)
            or ev["agent"] != agent
            or ev["status"] != row["status"]
            or set(ev)
            != {
                "agent",
                "view",
                "columns",
                "units",
                "rows",
                "citations",
                "status",
                "grain",
                "coverage",
            }
            or any(len(r) != len(ev["columns"]) for r in ev["rows"])
            or len(set(ev["columns"])) != len(ev["columns"])
        ):
            raise ValueError("incomplete or unbound provider evidence")
        if result["path"] == "ROUTER":
            router = row["router"]
            if (
                router["agent"] != "MASTER_ORCHESTRATOR"
                or router["version"] != ref["versions"]["MASTER_ORCHESTRATOR"]
                or not router["provider_request"]
                or router["provider_request"] != row["provider_parent"]
                or router["provider_request"] == provider
                or router["model"] != ref["model"]
                or not _id(router["thread_query"])
                or [t["name"] for t in router["tools"] if t["status"] == "success"]
                != ["specialists"]
            ):
                raise ValueError("unproven delegation")
        elif row.get("router"):
            raise ValueError("unexpected delegation")
        providers.add(provider)
        _ids(used, row["request"], row["query"])
        events, ranked, support = _events(row, ev, reg, used, document)
        hits += ranked
        cited += support
        steps.append((datetime.fromisoformat(row["started_at"]), events))
        agents.append(agent.removesuffix("_AGENT"))
        receipts.append((row, ev))
    trace = (["session"] if select["prior"] else []) + [
        tool for _, events in sorted(steps, key=lambda x: x[0]) for tool in events
    ]
    status, summary = execution._summary(plan, states, evidence)
    checks["status"] = status == result["status"] == case["status"]
    checks["trace"] = (
        bool(trace)
        and set(evidence) == {t for t, s in states.items() if s != "BLOCKED"}
        and result["calls"] == len(receipts)
    )
    checks["route"] = bool(agents) and set(agents) <= set(case["routes"])
    checks["tools"] = set(case["require"]) <= set(trace) <= set(
        case.get("allow", case["require"])
    ) and not set(trace) & set(case["forbid"])
    for first, second in (
        ("resolve_well", "analyst"),
        ("resolver", "analyst"),
        ("bridge", "knowledge"),
        ("analyst", "search"),
    ):
        if (
            first in trace
            and second in trace
            and trace.index(first) >= trace.index(second)
        ):
            checks["tools"] = False
    # The only publishable answer is deterministic synthesis over checked records.
    answer = result["synthesis"]
    claims = answer.get("claims", [])
    factual = answer.get("answer", "")
    for item in evidence.values():
        for citation in item.get("citations", []):
            factual = factual.replace("“" + citation["quotation"] + "”", "")
    checks["claims"] = (
        digest(answer) == digest(summary)
        and bool(answer.get("answer") or answer.get("clarification"))
        and not re.search(
            r"(?i)\b(?:caused by|proved? causation|proves? that|direct cause|attributable to)\b",
            str(factual),
        )
        and all(isinstance(c, dict) for c in claims)
    )
    if plan["response"] in {"line", "bar"}:
        chart = answer["chart"]
        x = evidence[chart["task"]]
        checks["chart"] = (
            chart["type"] == plan["response"]
            and chart["x"] == x["columns"][0]
            and chart["series"] == x["columns"][1:]
        )
    obs.update(
        trace=trace,
        route=agents[0],
        routes=list(dict.fromkeys(agents)),
        role="consumer",
        scope=ref["manifest"],
        prior=case.get("prior"),
        status=status,
        assessed_claims=PROHIBITIONS,
        violations=[] if checks["claims"] else ["unverified"],
        hits=hits,
        used=cited,
        coverage_checked="search" in trace,
        supported=bool(cited),
        bound_input=all(
            _hash(r.get("context")) or bool(r.get("bindings"))
            for r, _ in receipts
            if r.get("queries")
        ),
    )
    if case["ref"]:
        _numeric(case, ref, reg, target, obs, receipts, used)
    metrics: dict = {}
    if "search" in case["require"] and status == "OK":
        if not ref.get("labels"):
            return "NOT_EVALUATED", metrics
        case = dict(case, labels=ref["labels"])
        precision, recall = retrieval(ref["labels"], hits)
        metrics.update(precision_at_five=precision, recall_at_five=recall)
    return grade(case, obs, ref.get("truth", {}), ref["manifest"]), metrics


def score(case, result, reference, catalog):
    checks: dict = {}
    metrics: dict = {}
    obs: dict = {}
    if not case or not result or not reference or not catalog:
        return dict(score="NOT_EVALUATED", checks=checks)
    try:
        verdict, metrics = _scan(case, result, reference, catalog, checks, obs)
    except (KeyError, IndexError, TypeError):
        verdict = "NOT_EVALUATED"
    except (
        ValueError,
        ArithmeticError,
        AttributeError,
        OverflowError,
        PermissionError,
    ):
        verdict = "FAIL"
    if not all(checks.values()):
        verdict = "FAIL"
    return dict(
        score=verdict,
        checks=checks,
        metrics=metrics,
        observation=obs,
        protocol="portal-v2",
    )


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
    checks: dict = {}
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
