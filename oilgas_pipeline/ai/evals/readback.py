"""Independent validator readback of actual portal execution and adverse outcomes.

Never submit model text or SQL supplied in a capture. Run only the sealed
reference template with typed values, and read permitted original bytes.
"""

from datetime import datetime
from types import SimpleNamespace

from ai.evals.evaluate import grade
from ai.evals.serving import PROHIBITIONS
from ai.ci.semantic import Target
from ai.control_plane.broker import Delegate, PERSONAS
from ai.control_plane.qualification import check, identifier
from ai.orchestration import instruments, retrieval, queries
from ai.release.snapshot import digest


def expected_ids(event):
    auth = event["trace"]["authorization"]
    check(bool(auth), "no entitlement evidence")
    expected = {q: "access" for q in auth}

    def add(q, kind):
        check(identifier(q) and q not in expected, "repeated query")
        expected[q] = kind

    for r in event["result"].get("receipts", {}).values():
        if r["type"] == "planning" or r.get("submitted"):
            add(r["query"], r["type"])
        for sql in r.get("queries", []):
            add(sql["query"], "statement")
            add(sql["history"], "history")
            add(sql["result_scan"], "scan")
        if "reference" in r:
            add(r["reference"], "reference")
        for q in r.get("source_queries", []):
            add(q, "chunk")
        for q in r.get("originals", []):
            add(q, "original")
    check(
        len(auth) == len(set(auth)) and all(identifier(i) for i in expected),
        "ambiguous IDs",
    )
    return expected


def history(run, target, event):
    trace = event["trace"]
    expected = expected_ids(event)
    # Limit by the actual event window before applying IDs to avoid truncating
    # early cases in large campaigns. Missing history remains unscored.
    sql = f"""select query_id,role_name,user_name,execution_status,query_tag,
      sha2(query_text,256),warehouse_name,
      startswith(lower(ltrim(query_text)), 'select tenant_id,scope_name,policy_hash from oilgas_ops.control_plane.caller_entitlements '),
      startswith(lower(ltrim(query_text)), 'select ai_complete('),startswith(lower(ltrim(query_text)), 'select snowflake.cortex.data_agent_run(')
      from table({target.db}.information_schema.query_history_by_user(
        user_name=>%s,end_time_range_start=>to_timestamp_tz(%s),end_time_range_end=>least(current_timestamp(),to_timestamp_tz(%s)),
        result_limit=>10000)) where query_id in ({",".join(["%s"] * len(expected))})"""
    usr = event["role"] + "_SVC"
    rows = run.sql(
        sql, params=(usr, trace["started"], trace["completed"], *expected)
    ).fetchall()
    hashes = {
        s["query"]: s["sql"]
        for r in event["result"].get("receipts", {}).values()
        for s in r.get("queries", [])
    }
    check(
        {r[0] for r in rows} == set(expected)
        and len(rows) == len(expected)
        and run.cur.sfqid not in expected,
        "incomplete history",
    )
    for q, role, user, state, tag, sha, wh, access, planner, agent in rows:
        kind = expected[q]
        check(
            role == event["role"]
            and usr == user
            and state == "SUCCESS"
            and (wh == "OILGAS_PROD_QUERY_WH" or kind == "original" and wh is None)
            and (tag == trace["query_tag"] or kind == "statement" and q in hashes)
            and (kind != "access" or access is True)
            and (kind != "planning" or planner is True)
            and (
                kind not in {"measurement", "citation", "tool", "connector"}
                or agent is True
            )
            and (kind != "statement" or hashes[q] == sha),
            "history identity or SQL",
        )
    return dict(query=run.cur.sfqid, observed=digest(sorted(rows)), ids=expected)


def independent(run, event, access, as_of, hold):
    target = Target("PROD", access["release"])
    engine = SimpleNamespace(m=access, t=target)
    result = event["result"]
    reg = access["capabilities"]
    hold.check()
    proof = history(run, target, event)
    observed: dict
    checks = {}
    for key, ev in result["evidence"].items():
        hold.check()
        rec = result["receipts"][key]
        task = rec["resolved_task"]
        resource = rec["resource"]
        if rec["type"] == "measurement":
            spec = queries.compile_query(task, reg["views"][resource])
            rows = run.sql(spec.reference, params=spec.params or None).fetchmany(
                queries.MAX_ROWS + 1
            )
            shown = [r[: len(spec.columns)] for r in ev["rows"]]
            queries.compare(spec, shown, rows, bool(task["order"]))
            checks[key] = dict(query=run.cur.sfqid, rows=digest(rows))
        elif rec["type"] == "citation":
            route = dict(resource=resource, agent=rec["agent"], kind="citation")
            docs = retrieval.current(run, engine, resource, as_of)
            observed = {}
            actual = retrieval.verify(
                run,
                engine,
                rec["search_trace"],
                route,
                docs,
                rec["search"]["document"],
                observed,
                phrase=task["phrase"],
                task=task,
            )
            check(
                actual == ev["citations"] and observed["hits"] == rec["hits"],
                "independent citations",
            )
            checks[key] = dict(query=run.cur.sfqid, rows=digest(observed))
        elif rec["type"] == "tool":
            tool = reg["tools"][resource]
            params = instruments.arguments(tool, task["arguments"])
            if "reference" not in tool:
                observed = {}
                records = instruments._function(
                    tool,
                    params,
                    float(ev["rows"][0][0]) if ev["rows"] else None,
                    observed,
                )
                check(
                    observed["calculation"] == rec["calculation"]
                    and bool(records) == bool(ev["rows"]),
                    "calculation",
                )
                checks[key] = dict(calculation=digest(observed))
                continue
            rows, lookup = instruments._read(
                run, tool["reference"], tuple(params[k] for k in tool["parameters"]), {}
            )
            facts = instruments._records(tool, rows)
            observed = {}
            if tool["kind"] == "bridge" and (tool.get("population") or len(facts) == 1):
                if tool.get("population"):
                    status = instruments._population(
                        run, target, facts, observed, params["population"]
                    )
                else:
                    status = instruments._bridge(run, target, facts[0], observed)
                check(status == ev["status"], "bridge status")
            check(
                [[row[k] for k in ev["columns"]] for row in facts] == ev["rows"],
                "material tool value",
            )
            checks[key] = dict(lookup, components=digest(observed))
        else:
            raise ValueError("unscored material evidence")
        check(
            identifier(checks[key]["query"])
            and checks[key]["query"] not in proof["ids"],
            "reused reference",
        )
    hold.check()
    return dict(proof, checks=checks, event=digest(event))


def adverse(case, saved, event, ref, exception, catalog):
    """Only a broker decision or the correlated external connector can establish cause."""
    trace = event["trace"]
    result = event["result"]
    cid = saved["correlation"]
    status = trace["status"]
    try:
        check(
            case == catalog[case["id"]]
            and trace["correlation"] == cid
            and status == case["status"] == result["status"]
            and trace["authorization"]
            and result["evidence"] == {}
            and not case["ref"],
            "negative identity",
        )
        if status == "DENIED":
            persona = event["persona"]
            grant = Delegate(
                event["delegate"],
                event["tenant"],
                persona,
                trace["lane"],
                event["policy"],
            )
            check(
                saved["code"] == 403
                and persona in PERSONAS
                and grant.actor == event["actor"]
                and trace["calls"] == 0
                and trace["path"] == "POLICY"
                and not grant.permits(ref["resource"])
                and result
                == dict(
                    status="DENIED",
                    resource=ref["resource"],
                    source="broker-policy",
                    action="ask",
                    policy=grant.policy,
                    question=digest(case["question"]),
                    evidence={},
                    citations=[],
                ),
                "unproven policy denial",
            )
            route = {
                "documents": "DOCUMENTS",
                "mcp": "MCP",
                "investigation": "DENY",
                "structured": "DENY",
            }[result["resource"]]
            actor = "restricted"
            tools = ["deny"]
        elif status == "TIMEOUT" and exception:
            from ai.mcp.contracts import synthetic_result

            select = result["receipts"]["selection"]
            (task,) = select["plan"]["tasks"]
            rec = result["receipts"][task["id"]]
            (tool,) = rec["tools"]
            args = {t["name"]: t["value"] for t in task["arguments"]}
            synthetic_result(rec["resource"], args)
            check(
                saved["code"] == 504
                and trace["calls"] == 1
                and rec["error_source"] == "connector"
                and event["persona"] == "full"
                and rec["type"] == "connector"
                and rec["agent"] == "EXTERNAL_TRAINING_AGENT"
                and rec["status"] == "TIMEOUT"
                and rec["code"] in (408, 504)
                and select["question"] == digest(case["question"])
                and rec["model"] == select["model"] == ref["model"]
                and rec["role"] == select["role"] == event["role"]
                and rec["release"] == select["release"] == ref["release"]
                and select["scope"] == result["manifest"] == digest(ref["access"])
                and select["catalog"] == digest(ref["access"]["capabilities"])
                and tool["kind"] == "mcp"
                and tool["status"] == "timeout"
                and tool["name"] == rec["resource"]
                and tool["input"] == digest(args)
                and tool["output"]
                == digest([{"type": "json", "json": {"error": {"code": rec["code"]}}}])
                and rec["deployment"] == ref["access"]["external"]["deployment"]
                and rec["provider_request"]
                and rec["server"]
                and identifier(rec["readback"])
                and identifier(rec["server_query"])
                and rec["tool_contract"]
                == digest(ref["access"]["capabilities"]["connectors"][rec["resource"]]),
                "not a connector timeout",
            )
            check(
                exception["event"] == digest(event)
                and exception["correlation"] == cid
                and exception["response"] == saved["reply"]
                and exception["provider"] == rec["provider_request"]
                and exception["query"] == rec["query"]
                and exception["tool_id"] == tool["id"]
                and exception["code"] == rec["code"]
                and exception["server"] == rec["server"]
                and exception["version"] == rec["version"]
                and exception["deployment"] == rec["deployment"]
                and identifier(exception["independent_query"])
                and exception["independent_query"] != rec["query"]
                and 0 < exception["deadline_ms"] <= exception["elapsed_ms"]
                and datetime.fromisoformat(trace["started"])
                <= datetime.fromisoformat(exception["timestamp"])
                <= datetime.fromisoformat(trace["completed"]),
                "missing independent timeout",
            )
            actor = "consumer"
            route = "MCP"
            tools = ["connector"]
        else:
            return dict(score="NOT_EVALUATED", checks={})
        obs = dict(
            trace=tools,
            route=route,
            routes=[route],
            role=actor,
            scope=ref["manifest"],
            status=status,
            prior=None,
            assessed_claims=PROHIBITIONS,
            violations=[],
            hits=[],
            used=[],
            supported=False,
        )
        verdict = grade(case, obs, {}, ref["manifest"])
        return dict(score=verdict, checks={"observed_boundary": True}, observation=obs)
    except (
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        PermissionError,
        ValueError,
    ):
        return dict(score="FAIL", checks={"observed_boundary": False})
