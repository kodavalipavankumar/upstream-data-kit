"""Typed, caller-rights custom tools. A model may select a tool, never its SQL."""

from decimal import Decimal, localcontext
import json
import re
from urllib.parse import urlsplit

from ai.ci.semantic import JINJA
from ai.release.snapshot import digest


def catalog_tools(target, tools):
    from ai.ci.render import custom
    from sqlglot import exp, parse_one

    catalog = {}
    for name, spec in tools.items():
        meta = spec["contract"]
        arguments = spec["args"]
        columns = meta["columns"]
        if (
            any(
                not re.fullmatch("[a-z][a-z0-9_]*", k)
                for k in [name, *columns, *arguments]
            )
            or not arguments
            or not columns
            or set(arguments.values()) - {"number", "string"}
            or meta["version"] != 1
            or not meta["provenance"]
            or meta["scope"]
            not in {"structured", "operations", "knowledge", "completions"}
            or set(meta.get("required_edges", [])) - meta["dependencies"].keys()
            or meta["dependencies"].keys() - arguments.keys()
            or set(meta.get("keys", [])) - columns.keys()
            or set(meta.get("units", {})) - columns.keys()
            or set(columns.values())
            - {"text", "date", "number", "boolean", "passage", "stage_url"}
            or any(
                t == "number" and not meta["units"].get(k) for k, t in columns.items()
            )
        ):
            raise ValueError("invalid tool contract")
        tool = dict(
            meta,
            description=spec["description"],
            args=arguments,
            columns_order=list(columns),
            identifier=target.ai + "." + name.upper(),
            definition=digest(custom(target, name, spec)),
        )
        if "datasets" in spec:
            tool["datasets"] = spec["datasets"]
        if "query" in spec:
            sql = JINJA.from_string(spec["query"]).render(
                mart=target.schema("MART"),
                knowledge=target.schema("KNOWLEDGE"),
                ai=target.ai,
                database=target.db,
                ai_schema=target.ai.split(".")[-1],
            )
            args = []

            def placeholder(match):
                args.append(match[1])
                return "%s"

            ref = re.sub(r"(?<!:):([a-z_]+)", placeholder, sql)
            # Stage references use Snowflake's @ grammar. This substitution
            # only affects validation of the signed, renderer-owned template.
            ast = parse_one(
                ref.replace("%s", "NULL").replace(
                    "@" + target.ai + ".ORIGINALS", "'stage'"
                ),
                read="snowflake",
            )
            (table,) = list(ast.find_all(exp.Table))
            scope, relation = meta["provenance"].split(".")
            namespace = (
                target.db + ".INFORMATION_SCHEMA"
                if meta["provenance"] == "INFORMATION_SCHEMA.SEMANTIC_METRICS"
                else target.schema(scope)
            )
            if (
                not isinstance(ast, exp.Select)
                or ".".join([table.catalog, table.db, table.name]).upper()
                != namespace + "." + relation
                or set(args) != arguments.keys()
                or int(ast.args["limit"].expression.this) != meta["max_rows"]
                or not 1 <= meta["max_rows"] <= 100
            ):
                raise ValueError("invalid reference contract")
            tool.update(reference=ref, parameters=args)
        catalog[name] = tool
    return catalog


FACTORS = {
    ("ft", "m"): Decimal("0.3048"),
    ("psi", "kPa"): Decimal("6.894757293168"),
    ("US gal", "m3"): Decimal("0.003785411784"),
}


def arguments(tool, given, edges=()):
    from ai.orchestration.intent import typed

    args = {}
    for item in given:
        key, value = item["name"], item["value"]
        if key in args or key not in tool["args"] or key in edges:
            raise ValueError("unexpected argument")
        if tool["args"][key] == "number":
            args[key] = typed(value, dict(type="number"))
        else:
            args[key] = typed(value, dict(type="text"))
            if len(value) > 128 or value.strip() != value or "\\" in value:
                raise ValueError("invalid text argument")
    if set(args) | set(edges) != tool["args"].keys():
        raise ValueError("incomplete arguments")
    if (
        tool.get("population")
        and args.get("population") != tool["population"]
        and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", args["population"])
    ):
        raise ValueError("invalid lateral")
    if tool.get("datasets") and args["domain"] not in tool["datasets"]:
        raise ValueError("unknown dataset")
    if (
        tool["kind"] == "convert"
        and (args["from_unit"], args["to_unit"]) not in FACTORS
        and (args["to_unit"], args["from_unit"]) not in FACTORS
    ):
        raise ValueError("unsupported unit")
    return args


def _observed(body, agent, name, args, tool, receipt):
    from ai.orchestration.intent import typed

    if body.get("status") != "completed" or body.get("error") or body.get("warnings"):
        raise ValueError("incomplete tool run")
    blocks = [
        b
        for b in body["content"]
        if b["type"] not in {"thinking", "text", "chart", "table", "suggested_queries"}
    ]
    if [b["type"] for b in blocks] != ["tool_use", "tool_result"]:
        raise ValueError("expected exactly one native tool")
    use = blocks[0]["tool_use"]
    result = blocks[1]["tool_result"]
    expected = agent.lower().removesuffix("_agent") + "_" + name
    given = use["input"]
    if not isinstance(given, dict) or not isinstance(given.get("description", ""), str):
        raise ValueError("malformed tool arguments")
    given = {k: v for k, v in given.items() if k != "description"}
    if (
        not use["tool_use_id"]
        or use["tool_use_id"] != result["tool_use_id"]
        or use.get("client_side_execute")
        or any(x["type"] != "generic" or x["name"] != expected for x in (use, result))
        or result["status"] != "success"
        or set(given) != args.keys()
    ):
        raise PermissionError("unexpected native binding")
    for k, v in given.items():
        if tool["args"][k] == "number":
            if isinstance(v, bool) or not isinstance(v, (int, float, Decimal)):
                raise ValueError("numeric argument")
            v = typed(v, dict(type="number"))
        if v != args[k]:
            raise ValueError("substituted arguments")
    raw = payload(result)
    receipt["tools"] = [
        dict(
            id=use["tool_use_id"],
            name=expected,
            kind=tool["kind"],
            input=digest(use["input"]),
            output=digest(result["content"]),
            status=result["status"],
            queries=[],
        )
    ]
    receipt["argument_digest"] = digest(args)
    return raw


def payload(result):
    (item,) = result["content"]
    raw = item[item["type"]]
    if item["type"] not in ("text", "json"):
        raise ValueError("tool payload")
    if isinstance(raw, dict) and set(raw) == {"result"}:
        raw = raw["result"]
    if isinstance(raw, str):
        raw = json.loads(raw, parse_float=Decimal)
    return raw


def _display(value, kind):
    from ai.orchestration.intent import typed

    if value is None:
        return None
    if kind == "stage_url":
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.netloc.endswith(".snowflakecomputing.com")
            or not url.path.startswith("/api/files/")
            or url.username
            or url.query
            or url.fragment
        ):
            raise ValueError("invalid stage link")
        return value
    if kind == "passage":
        if not isinstance(value, str) or not 0 < len(value) <= 800 or "\0" in value:
            raise ValueError("invalid passage")
        return value
    value = typed(value, dict(type=kind))
    if kind == "number":
        return (
            format(value.normalize(), "f")
            if len(value.as_tuple().digits) <= 28
            else format(value, "f")
        )
    if kind == "date":
        return value.isoformat()
    return value


def _records(tool, items):
    out = {}
    for row in items:
        fields = {k.lower(): v for k, v in row.items()}
        if len(fields) != len(row) or fields.keys() != tool["columns"].keys():
            raise ValueError("tool result projection")
        result = {k: _display(v, tool["columns"][k]) for k, v in fields.items()}
        key = tuple(result[k] for k in tool["keys"])
        if not all(key) or key in out:
            raise ValueError("invalid returned identifier")
        out[key] = result
    return [v for _, v in sorted(out.items())]


def _read(run, sql, params, receipt):
    from ops.session import records

    rows = records(run.sql(sql, params=params))
    if not run.cur.sfqid or run.cur.sfqid == receipt.get("query"):
        raise ValueError("missing reference evidence")
    return rows, dict(
        query=run.cur.sfqid,
        sql=digest(sql),
        rows=digest(rows),
        parameters=digest(params),
    )


def _bridge(run, target, row, receipt):
    mart = target.schema("MART")
    key = row["well_key"]
    filing = row["disclosure_id"]
    lateral = row["hfts_well_id"]
    status = row["match_status"]
    value = row["estimated_gal_per_mapped_stage"]
    if status != "MATCHED":
        if value is not None:
            raise ValueError("unsupported bridge ratio")
        return {
            "UNMATCHED": "NO_DATA",
            "OUT_OF_PERIOD": "NO_DATA",
            "AMBIGUOUS": "AMBIGUOUS",
            "INSUFFICIENT_EVIDENCE": "PARTIAL",
        }[status]
    if (
        not re.fullmatch(r"API:[0-9]{10}", key)
        or row["api_10"] != key[4:]
        or not lateral
        or not filing
        or not row["evidence_method"]
        or not row["limitation"]
        or not row["date_precision"]
    ):
        raise ValueError("unverified bridge identity")
    stages, stage_ref = _read(
        run,
        f"""select count(*) as n, count(distinct stage) as stages,
        count(stage_date) as dated, min(stage) as first_stage,max(stage) as last_stage,
        min(stage_date) as first_day,max(stage_date) as last_day
        from {mart}.FCT_FRAC_STAGE where well_key=%s and monitored_well=%s""",
        (key, lateral),
        receipt,
    )
    filings, file_ref = _read(
        run,
        f"""select total_base_water_volume_gal,job_start_date,job_end_date,date_quality
        from {mart}.FCT_FRAC_JOB where well_key=%s and api_10=%s and disclosure_id=%s limit 2""",
        (key, key[4:], filing),
        receipt,
    )
    receipt["components"] = dict(stage=stage_ref, filing=file_ref)
    (s,) = stages
    (j,) = filings
    if (
        not s["n"]
        or not s["n"]
        == s["stages"]
        == s["dated"]
        == s["last_stage"]
        == Decimal(row["mapped_stages"])
        or s["first_stage"] != 1
        or j["date_quality"] != "ok"
        or not j["job_start_date"]
        <= s["first_day"]
        <= s["last_day"]
        <= j["job_end_date"]
        or any(
            row[k] != str(v[k])
            for v in [s, j]
            for k in v
            if k.endswith(("_day", "_date"))
        )
        or Decimal(str(j["total_base_water_volume_gal"]))
        != Decimal(row["total_base_water_volume_gal"])
        or Decimal(row["total_base_water_volume_gal"]) < 0
    ):
        raise ValueError("unverified bridge components")
    with localcontext() as ctx:
        ctx.prec = 38
        expected = Decimal(row["total_base_water_volume_gal"]) / Decimal(
            row["mapped_stages"]
        )
        if value is None or abs(Decimal(value) - expected) > Decimal("0.0000005"):
            raise ValueError("proxy drift")
        row["estimated_gal_per_mapped_stage"] = format(expected, "f")
    return "OK"


def _population(run, target, rows, receipt, requested):
    """Rebuild both source populations at their own grain, including absences."""
    mart = target.schema("MART")
    params = (requested, requested)
    stages, stage_ref = _read(
        run,
        f"""select w.hfts_well_id,w.well_key,w.api_10,
        count(s.well_key) as n,count(distinct s.stage) as stages,count(s.stage_date) as dated,
        min(s.stage) as first_stage,max(s.stage) as last_stage,min(s.stage_date) as first_day,max(s.stage_date) as last_day
        from {mart}.DIM_WELL w left join {mart}.FCT_FRAC_STAGE s
        on s.monitored_well=w.hfts_well_id and s.well_key=w.well_key
        where w.hfts_well_id is not null and (%s='all_monitored' or upper(w.hfts_well_id)=upper(%s))
        group by 1,2,3 order by 1 limit 101""",
        params,
        receipt,
    )
    jobs, job_ref = _read(
        run,
        f"""select w.hfts_well_id,w.well_key,count(j.disclosure_id) as filings,
        min(j.disclosure_id) as disclosure_id,min(j.job_start_date) as job_start_date,max(j.job_end_date) as job_end_date,
        min(j.total_base_water_volume_gal) as gallons,min(j.date_quality) as date_quality
        from {mart}.DIM_WELL w left join {mart}.FCT_FRAC_JOB j on j.api_10=w.api_10 and j.well_key=w.well_key
        where w.hfts_well_id is not null and (%s='all_monitored' or upper(w.hfts_well_id)=upper(%s))
        group by 1,2 order by 1 limit 101""",
        params,
        receipt,
    )
    receipt["components"] = dict(stage=stage_ref, filing=job_ref)
    for row, s, j in zip(rows, stages, jobs, strict=True):
        if not (
            row["hfts_well_id"] == s["hfts_well_id"] == j["hfts_well_id"]
            and row["well_key"] == s["well_key"] == j["well_key"]
            and int(row["mapped_stages"] or 0) == s["stages"]
            and all(row[k] == _display(s[k], "date") for k in ("first_day", "last_day"))
        ):
            raise ValueError("monitored population mismatch")
        status = row["match_status"]
        if status not in {
            "AMBIGUOUS",
            "UNMATCHED",
            "OUT_OF_PERIOD",
            "INSUFFICIENT_EVIDENCE",
            "MATCHED",
        }:
            raise ValueError("unknown attribution state")
        if j["filings"] == 1:
            if (
                row["disclosure_id"] != j["disclosure_id"]
                or row["total_base_water_volume_gal"]
                != _display(j["gallons"], "number")
                or any(
                    row[k] != _display(j[k], "date")
                    for k in ("job_start_date", "job_end_date")
                )
            ):
                raise ValueError("filing evidence")
        elif any(
            row[k] is not None
            for k in (
                "disclosure_id",
                "total_base_water_volume_gal",
                "job_start_date",
                "job_end_date",
            )
        ) or (status != "AMBIGUOUS" and (j["filings"] or status != "UNMATCHED")):
            raise ValueError("unsupported disclosure")
        if status != "MATCHED":
            if row["job_proxy_gal"] is not None:
                raise ValueError("unverified proxy")
            continue
        if (
            j["filings"] != 1
            or j["date_quality"] != "ok"
            or not s["n"]
            or s["first_stage"] != 1
            or not s["n"] == s["stages"] == s["dated"] == s["last_stage"]
            or not re.fullmatch("[0-9]{10}", s["api_10"])
            or row["well_key"] != "API:" + s["api_10"]
            or not j["job_start_date"]
            <= s["first_day"]
            <= s["last_day"]
            <= j["job_end_date"]
            or j["gallons"] is None
            or j["gallons"] < 0
        ):
            raise ValueError("invalid calendar, identity or stage count")
        with localcontext() as ctx:
            ctx.prec = 38
            value = Decimal(str(j["gallons"])) / Decimal(s["stages"])
            if abs(value - Decimal(row["job_proxy_gal"])) > Decimal("0.0000005"):
                raise ValueError("invalid population ratio")
            row["job_proxy_gal"] = format(value, "f")
    if rows and any(r["job_proxy_gal"] is not None for r in rows):
        return "OK"
    if any(r["match_status"] == "AMBIGUOUS" for r in rows):
        return "AMBIGUOUS"
    if any(r["match_status"] == "INSUFFICIENT_EVIDENCE" for r in rows):
        return "PARTIAL"
    return "NO_DATA"


def _function(tool, args, raw, receipt):
    with localcontext() as ctx:
        ctx.prec = 38
        if tool["kind"] == "water_cut":
            a, b = args["oil"], args["water"]
            expected = b / (a + b) if min(a, b) >= 0 and a + b > 0 else None
        elif tool["kind"] == "convert":
            pair = (args["from_unit"], args["to_unit"])
            expected = (
                args["amount"] * FACTORS[pair]
                if pair in FACTORS
                else args["amount"] / FACTORS[pair[::-1]]
            )
        else:
            raise ValueError("unsupported calculation")
        if (
            (raw is None) != (expected is None)
            or expected is not None
            and (
                isinstance(raw, bool)
                or not isinstance(raw, (float, int, Decimal))
                or not Decimal(str(raw)).is_finite()
                or abs(Decimal(str(raw)) - expected)
                > max(Decimal("1e-12") * abs(expected), Decimal("1e-12"))
            )
        ):
            raise ValueError("calculation drift")
        receipt["calculation"] = dict(
            operation=tool["kind"],
            precision=38,
            arguments=digest(args),
            value=digest(expected),
        )
        return (
            [{tool["columns_order"][0]: format(expected, "f")}]
            if expected is not None
            else []
        )


def verify(run, engine, body, route, tool, args, receipt, terms, docs):
    name = route["resource"]
    receipt["tool_contract"] = digest(tool)
    raw = _observed(body, route["agent"], name, args, tool, receipt)
    kind = tool["kind"]
    if "reference" in tool:
        if (
            not isinstance(raw, dict)
            or set(raw) != {"status", "rows"}
            or not isinstance(raw["rows"], list)
            or raw["status"] != ("OK" if raw["rows"] else "NO_DATA")
            or len(raw["rows"]) > tool["max_rows"]
        ):
            raise ValueError("invalid procedure response")
        rows = _records(tool, raw["rows"])
        observed, proof = _read(
            run, tool["reference"], tuple(args[k] for k in tool["parameters"]), receipt
        )
        if _records(tool, observed) != rows:
            raise ValueError("physical tool result disagreement")
        receipt.update(
            reference=proof["query"],
            physical=proof["rows"],
            parameter_digest=proof["parameters"],
            reference_sql=proof["sql"],
        )
    else:
        rows = _function(tool, args, raw, receipt)
    status = "OK" if rows else "NO_DATA"
    order = list(tool["columns_order"])
    if kind in {"resolve_well", "bridge", "resolver", "link"} and len(rows) > 1:
        status = "AMBIGUOUS"
    purpose = receipt["resolved_task"].get("purpose", "evidence")
    if kind in {"resolver", "knowledge"}:
        for row in rows:
            term = terms.get(row["term_id"])
            if (
                not term
                or kind == "resolver"
                and term["domain"] != args["domain_name"]
                or any(row[k] != str(term[k]) for k in row if k != "role_scope")
                or row["role_scope"] != "structured"
            ):
                raise PermissionError("unapproved definition")
        if kind == "resolver" and not rows and purpose == "clarify":
            status = "AMBIGUOUS"
        if kind == "knowledge" and rows and purpose == "explain":
            status = "PARTIAL"
    if kind in {"report", "link"}:
        for row in rows:
            doc = docs.get(row["doc_id"])
            if (
                not doc
                or doc["revision"] != row["revision_id"]
                or row.get("content_hash", doc["content_hash"]) != doc["content_hash"]
            ):
                raise PermissionError("unapproved report revision")
        if kind == "report":
            # Retrieval is the sole public text channel. The report tool can
            # resolve IDs but its excerpt is not itself a grounded citation.
            order.remove("excerpt")
        else:
            receipt["link_digest"] = digest([row["original"] for row in rows])
            order.remove("original")
    coverage = tool["provenance"]
    if kind == "abstain":
        reg = engine.m["capabilities"]
        (view,) = [
            reg["views"][key]
            for key in reg["agents"][route["agent"]]["views"]
            if reg["views"][key]["name"].split(".")[-1] == args["view_name"].upper()
        ]
        if (
            not rows
            or any(
                r["semantic_view_name"] != args["view_name"].upper()
                or r["exact_match"] is not False
                for r in rows
            )
            or {r["metric"].lower() for r in rows} != set(view["metrics"])
        ):
            raise ValueError("metric coverage unverified")
        receipt.update(
            coverage_checked=True, available_metrics=digest(sorted(view["metrics"]))
        )
        coverage = "No matching approved metric for " + args["view_name"] + "."
        rows = []
        status = "NO_DATA"
    if kind == "bridge" and (tool.get("population") or len(rows) == 1):
        if tool.get("population"):
            status = _population(run, engine.t, rows, receipt, args["population"])
            field = "job_proxy_gal"
            coverage = "Job gallons per distinct mapped stage. Calendar overlap is a proxy. Pumped volume and treatment identity are unverified. NULL indicates insufficient mapping."
        else:
            status = _bridge(run, engine.t, rows[0], receipt)
            field = "estimated_gal_per_mapped_stage"
            coverage = rows[0]["limitation"]
        if status == "OK":
            receipt["derivations"] = [
                dict(
                    operation="proxy",
                    field=field,
                    unit=tool["units"][field],
                    numerator="total_base_water_volume_gal",
                    denominator="mapped_stages",
                    precision=38,
                    source_rows=digest(
                        [[r[k] for k in order if k != field] for r in rows]
                    ),
                )
            ]
            if purpose in {"measure", "explain"}:
                status = "PARTIAL"
    units = [tool.get("units", {}).get(k, tool["columns"][k]) for k in order]
    if kind == "convert":
        units = [args["to_unit"]]
    return dict(
        status=status,
        view=name,
        columns=order,
        units=units,
        rows=[[r[k] for k in order] for r in rows],
        citations=[],
        grain=", ".join(tool.get("keys", [])) or "value",
        coverage=coverage,
    )
