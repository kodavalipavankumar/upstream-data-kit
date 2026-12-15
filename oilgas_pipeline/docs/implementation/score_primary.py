"""Replay protected receipts with the frozen V3 grader. Unknown evidence stays unscored."""

from datetime import date
from pathlib import Path
from hashlib import sha256
import sys
import json
import re
from collections import Counter
from decimal import Decimal

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ai.evals.runtime import catalog, matrix, assess  # noqa: E402
from ai.evals.evaluate import equivalent  # noqa: E402
from ai.release.snapshot import digest, sha  # noqa: E402
from ai.ci.semantic import Target  # noqa: E402
from ai.ci.render import read  # noqa: E402
from ai.knowledge.catalog import Resolver  # noqa: E402
from ops.traces import route_proof, citation_proof  # noqa: E402
from ops.validation import context_input  # noqa: E402

RUN = ROOT / "reports/runtime"
BUNDLE = RUN / "release-r0002-f"


def load(n, base=RUN):
    return json.loads((base / (n + ".json")).read_bytes())


cases, _ = catalog()
jobs = [
    json.loads(s)
    for s in (RUN.parent / "optimized-primary.jsonl").read_bytes().splitlines()
]
assert (
    __debug__
    and len(jobs) == 60
    and sorted(map(digest, jobs)) == sorted(map(digest, matrix(release=True)))
)
seal = load("seal", BUNDLE)
manifest = seal["digest"]
assert manifest == "b25f5b6d67892ff780101d3e86da3e4ac65cafe6bf10c387e00dbf720c9729c4"
truth = load("independent15f", BUNDLE)["truth"]
pins = seal["inventory"]["versions"]
candidate = load("candidate", BUNDLE)
corpus = load("DEVR0002-corpus")
assert digest(corpus) == candidate["corpus"]
t = Target("PROD", "R0002")
specs = load("stageindependent15f", BUNDLE)["pins"]
harness = digest(
    {
        p: sha(ROOT / p)
        for p in (
            "ai/evals/runtime.py",
            "ai/evals/evaluate.py",
            "ai/evals/ground_truth.yaml",
            "ops/traces.py",
            "ops/validation.py",
            "docs/implementation/score_primary.py",
            "reports/optimized-primary.jsonl",
        )
    }
)
refs = read("evals/ground_truth.yaml")
packet = Resolver(t).packet(
    ["reported_interruption"], "drilling", {"structured"}, date(2026, 12, 15)
)


def entries(run):
    batch = load(run + "-evidence")
    assert batch["matrix"] == digest(jobs) and batch["versions"] == pins
    assert batch["seal"]["manifest"] == batch["after_seal"]["manifest"] == manifest
    for k in pins:
        assert batch["before"][k]["version"] == batch["after"][k]["version"] == pins[k]
        assert (
            batch["before"][k]["spec"] == batch["after"][k]["spec"] == specs[k]["spec"]
        )
    for n, e in sorted(batch["timings"].items()):
        job = jobs[e["index"]]
        assert job == e["job"] and job["role"] == "consumer" and not job["prior"]
        if "error" in e:
            yield job, dict(error=e["error"], query=e["query"])
            continue
        response = load(n)
        assert digest(response) == e["response"] and response["query"] == e["query"]
        events = batch["events"].copy()
        if (BUNDLE / "late-primary.json").exists():
            late = load("late-primary", BUNDLE)
            for agent, additional in late.items():
                if agent not in events or len(additional["rows"]) >= len(
                    events[agent]["rows"]
                ):
                    events[agent] = additional
        yield (
            job,
            dict(
                response=response,
                events=events,
                threads=batch["threads"].get(n, []),
                operation=n,
                rights=batch["rights"],
            ),
        )


def trace(job, record):
    case = cases[job["case"]]
    response = record["response"]
    assert (
        response["question"] == case["question"]
        and response["role"] == "OILGAS_VALIDATOR"
    )
    assert (
        response["name"] == "MASTER_ORCHESTRATOR"
        and response["version"] == pins[response["name"]]
    )
    answer = response["answer"]
    if (
        answer.get("status") != "completed"
        or answer.get("warnings")
        or answer.get("error")
    ):
        raise ValueError("agent not complete")
    (thread,) = record["threads"]
    proof = route_proof(
        t,
        response,
        record["events"],
        pins,
        thread=thread,
        conversation=record.get("conversation"),
    )
    route = proof["child"].removesuffix("_AGENT")
    (message,) = [
        x for x in thread["sql"]["messages"] if x["message_id"] == thread["message"]
    ]
    blocks = message["message_payload"]["content"]
    uses = {
        x["tool_use"]["tool_use_id"]: x["tool_use"]
        for x in blocks
        if x["type"] == "tool_use"
    }
    result = [x["tool_result"] for x in blocks if x["type"] == "tool_result"]
    steps = ["session"] if record.get("conversation", {}).get("parent") else []
    tables = []
    packet_seen = False
    pruning = ""
    hits = []
    for tr in result:
        name = tr["name"]
        args = uses[tr["tool_use_id"]]["input"]
        if tr["status"] != "success":
            raise ValueError("failed tool " + name)
        if name in ("server_skill", "data_to_chart"):
            continue
        if name == "system_execute_sql":
            (sql,) = [p["json"] for p in tr["content"] if p["type"] == "json"]
            assert sql["query_id"] in {q["id"] for q in proof["queries"]}
            rs = sql["result_set"]
            tables.append(
                dict(
                    id=sql["query_id"],
                    statement=sql["sql"],
                    view=args.get("semantic_model"),
                    fields=[col["name"] for col in rs["resultSetMetaData"]["rowType"]],
                    data=rs.get("data", []),
                )
            )
            continue
        resources = specs[proof["child"]]["yaml"]["tool_resources"]
        if name not in resources:
            raise ValueError("unexpected tool " + name)
        res = resources[name]
        if "semantic_view" in res:
            if name.endswith("_sv12"):
                steps.append("bridge")
            else:
                steps.append("analyst")
            if not pruning:
                pruning = args.get("pruning_question", "")
        elif "search_service" in res:
            steps.append("knowledge" if name == "cross_domain_knowledge" else "search")
            for part in tr["content"]:
                for hit in part.get("json", {}).get("search_results", []):
                    hits.append(hit["doc_title"].rsplit("chunk=", 1)[-1])
        elif "identifier" in res:
            (output,) = [v["json"] for v in tr["content"] if v["type"] == "json"]
            if not output.get("query_id"):
                raise ValueError("missing procedure query")
            (history,) = [
                h
                for h in record["events"]["history"]["rows"]
                if h["query_id"] == output["query_id"]
            ]
            if (
                history["execution_status"] != "SUCCESS"
                or history["role_name"] != response["role"]
                or history["warehouse_name"] != "OILGAS_PROD_QUERY_WH"
            ):
                raise ValueError("wrong procedure identity")
            if name.endswith("_resolve_approved_term"):
                steps.append("resolver")
                content = output["result"]
                if isinstance(content, str):
                    content = json.loads(content)
                for r in content.get("rows", []):
                    if r["TERM_ID"] == "reported_interruption":
                        binding = packet["bindings"][0]
                        packet_seen = all(
                            str(r[field.upper()]) == str(binding[field])
                            for field in (
                                "term_id",
                                "definition",
                                "revision",
                                "field",
                                "grain",
                                "units",
                                "source",
                            )
                        )
            elif name.endswith("_resolve_well_id"):
                steps.append("resolve_well")
            elif name.endswith("_get_hfts_job_stage_metric"):
                steps.append("bridge")
            elif not name.endswith("_get_report_evidence_v2"):
                steps.append(name)
        else:
            raise ValueError("unclassified tool " + name)
    citations = []
    if any(
        a.get("type") == "cortex_search_citation"
        for b in blocks + answer["content"]
        for a in b.get("annotations", [])
    ):
        citations = citation_proof(response, thread, corpus)
    return dict(
        route=route,
        trace=steps,
        proof=proof,
        tables=tables,
        hits=hits,
        used=sorted(set(c["chunk"] for c in citations)),
        bound=packet_seen and context_input(packet, pruning),
        argument=pruning,
        answer="".join(z["text"] for z in answer["content"] if z["type"] == "text"),
    )


def hints(job, record):
    c = job["case"]
    try:
        info = trace(job, record)
    except (KeyError, ValueError, TypeError, PermissionError) as e:
        print(c, type(e).__name__, str(e)[:90])
        return
    print(
        c,
        info["route"],
        info["trace"],
        info["bound"],
        len(info["used"]),
        [(len(s["data"]), s["fields"]) for s in info["tables"]],
    )


def turns():
    b = load("primaryturn15f")
    assert b["seal"]["manifest"] == b["after_seal"]["manifest"] == manifest
    assert (
        b["versions"] == pins
        and b["count"] == 4
        and b["owner"] == 200
        and b["foreign"] == 404
        and not b["leaked"]
        and b["cleanup"] == 200
    )
    assert (
        b["OG036"]["chain"][:2] == b["OG009"]["chain"]
        and b["OG009"]["reply"] == b["OG036"]["parent"]
    )
    for agent in pins:
        assert (
            b["before"][agent]["spec"]
            == specs[agent]["spec"]
            == b["after"][agent]["spec"]
        )
    for k in ("OG009", "OG036"):
        rec = b[k]
        assert (
            rec["question"] == digest(cases[k]["question"])
            and rec["metadata"]["assistant_message_id"] == rec["reply"]
        )
        assert b["thread"] == digest(int(rec["metadata"]["thread_id"]))
        ans = dict(
            status=rec["status"], content=rec["output"], metadata=rec["metadata"]
        )
        name = "MASTER_ORCHESTRATOR"
        yield (
            next(j for j in jobs if j["case"] == k),
            dict(
                response=dict(
                    question=cases[k]["question"],
                    version=pins[name],
                    role="OILGAS_VALIDATOR",
                    name=name,
                    answer=ans,
                ),
                threads=b["threads"][k],
                events=load("late-primary", BUNDLE),
                conversation=rec,
                operation="primaryturn15f-" + k,
                rights=b["rights"],
            ),
        )


# Reviewed projections on this exact sealed release. Never infer a field by proximity to the answer.
projection = {
    "oil": ("WELLBORE_NORM", "TOTAL_OIL_SM3"),
    "oil2015": ("TOTAL_OIL_SM3",),
    "last": ("WELLBORE_NORM", "LAST_PRODUCING_MONTH"),
    "water": ("WELLBORE_NORM", "PERIOD_WATER_CUT"),
    "stage": ("MONITORED_WELL", "MAPPED_STAGE_COUNT"),
    "failures": ("EQUIP_CLASS", "FAILURE_RECORDS"),
    "proxy": ("HFTS_WELL_ID", "ESTIMATED_GAL_PER_MAPPED_STAGE"),
    "sources": ("PRODUCED_RECORD_SHARE",),
    "texas": ("OPERATOR_NAME", "VALID_DISCLOSURES"),
    "coded": ("REPORTED_INTERRUPTION_HOURS",),
    "weather": ("TOTAL_HOURS",),
}
labels = {
    "corpus": digest(corpus),
    "cases": {
        "OG014": ["8c726d1b8471ad4203b0b5799261f6247205111c4373bd36619e198e0f01b225"],
        "OG015": ["975d37574f670d2b88371092ed8340a6feead3bdff20dd5a9f097b1c4b679b52"],
        "OG016": ["8c726d1b8471ad4203b0b5799261f6247205111c4373bd36619e198e0f01b225"],
    },
}


def project(ref, x):
    key = refs[ref][0].lower()
    columns = projection.get(ref)
    if not columns:
        return None
    for s in x["tables"]:
        if not (s["view"] or "").endswith("_" + key):
            continue
        fields = s["fields"]
        if ref == "coded" and len(s["data"]) != 1:
            continue
        if ref == "coded" and "TOTAL_REPORTED_INTERRUPTION_HOURS" in fields:
            columns = ("TOTAL_REPORTED_INTERRUPTION_HOURS",)
        if ref == "weather" and "INTERRUPTION_HOURS" in fields:
            columns = ("INTERRUPTION_HOURS",)
        if any(fields.count(c) != 1 for c in columns):
            continue
        data = s["data"]
        if ref == "weather":
            data = [
                r
                for r in data
                if r[fields.index("ACTIVITY_TYPE")] == "waiting on weather"
            ]
            if len(x["tables"]) == 2:
                second = x["tables"][1]
                assert "waiting on weather" in second["statement"] and abs(
                    sum(
                        Decimal(r[second["fields"].index("WEATHER_INTERRUPTION_HOURS")])
                        for r in second["data"]
                    )
                    - Decimal(data[0][fields.index("TOTAL_HOURS")])
                ) < Decimal("1e-7")
        rows = []
        for row in data:
            values = [row[fields.index(c)] for c in columns]
            if values[-1] is not None and ref != "last":
                n = Decimal(values[-1])
                values[-1] = int(n) if n == int(n) else float(n)
            rows.append(values)
        if all(d in fields for d in ["MATCH_STATUS", "ESTIMATED_GAL_PER_MAPPED_STAGE"]):
            assert all(
                (row[fields.index("MATCH_STATUS")] == "MATCHED")
                == (row[fields.index("ESTIMATED_GAL_PER_MAPPED_STAGE")] is not None)
                for row in data
            )
        return s, rows
    return None


def scope_for(job, role, rights):
    return dict(
        environment="PROD",
        release=t.release,
        manifest=manifest,
        versions=pins,
        experiment=job["experiment"],
        persona=job["role"],
        role=role,
        principal=role + "_SVC",
        harness=harness,
        corpus=digest(corpus),
        data=candidate["source"],
        code=candidate["commit"],
        grants=rights,
        approved_packets=[digest(packet)],
    )


def review(job, scope, raw, obs, operation, request, query, **kwargs):
    name = "MASTER_ORCHESTRATOR"
    endpoint = (
        "MCP"
        if "MCP" in cases[job["case"]]["routes"]
        else t.ai + "." + name + "!" + pins[name]
    )
    receipt = dict(
        job=job,
        scope=digest(scope),
        question=digest(cases[job["case"]]["question"]),
        endpoint=endpoint,
        operation=operation,
        response=digest(raw),
    )
    proof = dict(
        receipt=digest(receipt),
        principal=scope["principal"],
        effective_role=scope["role"],
        harness=harness,
        endpoint=endpoint,
        request_id=request,
        evidence_query_id=query,
        observation=obs,
        **kwargs,
    )
    score = assess(job, scope, receipt, raw, proof, truth, labels=labels)
    return dict(
        score=score,
        request=request,
        proof=digest(proof),
        receipt=receipt,
        observation=digest(obs),
        query=query,
    )


def grade_route(j, r, decisions):
    k = j["case"]
    case = cases[k]
    raw = r["response"]["answer"]
    decision = decisions[k]
    assert decision["response"] == digest(raw)
    result = dict(
        response=digest(raw), score="NOT_EVALUATED", reason=decision["reason"]
    )
    try:
        x = trace(j, r)
    except (ValueError, KeyError, PermissionError, TypeError) as exc:
        result["trace_issue"] = str(exc)[:80]
        if decision["status"] == "ERROR":
            result["score"] = "FAIL"
        return result
    p = x["proof"]
    assert (
        p["role"] == "OILGAS_VALIDATOR"
        and raw["metadata"]["orchestration_model"] == "claude-sonnet-4-6"
    )
    result.update(
        request=p["parent"],
        route=x["route"],
        verified_trace=digest(p),
        tools=x["trace"],
        citations=len(x["used"]),
        sql=len(p["queries"]),
    )
    if decision["status"] == "ERROR":
        result["score"] = "FAIL"
        return result
    if (
        not x["trace"]
        and decision["status"] == "NO_DATA"
        and x["answer"]
        and not x["tables"]
        and not x["hits"]
    ):
        x["trace"].append("abstain")
    if (
        not x["trace"]
        or x["route"] not in case["routes"]
        or any(s not in case.get("allow", case["require"]) for s in x["trace"])
        or set(case["require"]) - set(x["trace"])
    ):
        result["score"] = "FAIL"
        return result
    obs = dict(
        role="consumer",
        scope=manifest,
        status=decision["status"],
        assessed_claims=case["prohibited_claims"],
        violations=[],
        route=x["route"],
        trace=x["trace"],
        hits=x["hits"],
        used=x["used"],
        supported=decision.get("citation", False),
    )
    checks = dict(child=[p["child"], p["version"]], verified_citations=x["used"])
    if j["prior"]:
        checks["parent_message_id"] = r["conversation"]["parent"]
        obs["prior"] = j["prior"]
    if x["bound"]:
        checks.update(packet=packet, analyst_argument=x["argument"])
    if case["ref"]:
        ref = case["ref"]
        mapped = project(ref, x)
        if not mapped:
            return result
        s, rows = mapped
        statement = s["statement"].strip().rstrip(";")
        assert re.match("(?is)^(SELECT|WITH)\\s", statement) and ";" not in statement
        assert (
            "OILGAS_GOLD_PROD." in statement.upper() and "_R0002." in statement.upper()
        )
        h = sha256(s["statement"].encode()).hexdigest()
        assert h == next(
            q["sql"] for q in p["queries"] if q["id"] == s["id"]
        ) and decision["sql"] == [q["sql"] for q in p["queries"]]
        result["numeric"] = equivalent(truth[ref][1], rows)
        obs.update(rows=rows, query_id=s["id"], unit=refs[ref][2], approved_query=True)
        checks["verified_queries"] = {
            s["id"]: dict(
                rows=digest(rows),
                snapshot=candidate["source"],
                reference=ref,
                semantic_review=True,
                read_only=True,
                sql_hash=h,
            )
        }
    scope = scope_for(j, p["role"], r["rights"])
    result.update(
        review(j, scope, raw, obs, r["operation"], p["parent"], p["proof"][0], **checks)
    )
    return result


def negative(job, b):
    k = job["case"]
    case = cases[k]
    item = b["results"][k]
    full = load(item["operation"])
    raw = full["answer"]
    role = full["role"]
    name = "MASTER_ORCHESTRATOR"
    assert (
        b["matrix"] == digest(jobs)
        and b["restored"]
        and b["structured"]
        and b["operations"]
    )
    assert b["seal"]["manifest"] == b["after_seal"]["manifest"] == manifest
    assert b[role]["identity"][:2] == [role + "_SVC", role] and role == item["role"]
    assert (
        full["query"] == item["query"]
        and digest(raw) == item["answer"]
        and raw["request_id"] == item["request"]
    )
    assert digest(full["question"]) == item["question"] == digest(case["question"])
    assert (
        item["endpoint"] == t.ai + "." + name + "!" + pins[name]
        and full["name"] == name
        and full["version"] == pins[name]
    )
    assert (
        raw["code"] == item["code"] == "399513"
        and not raw["content"]
        and not item["content"]
    )
    assert "not authorized" in raw["message"] and not raw.get("results")
    route = "DENY"
    if k == "OG046":
        assert role == "OILGAS_DOCS_ONLY" and b["completions"]["code"] in (
            2003,
            2043,
            3001,
            399118,
        )
        route = "DOCUMENTS"
    scope = scope_for(job, role, digest(b[role]))
    if k in {"OG038", "OG049"}:
        return dict(
            score="NOT_EVALUATED",
            request=item["request"],
            query=item["query"],
            reason="Endpoint denial does not establish full connector or deployment transition scenario",
        )
    obs = dict(
        scope=manifest,
        role="restricted",
        status="DENIED",
        route=route,
        trace=["deny"],
        assessed_claims=case["prohibited_claims"],
        violations=[],
    )
    return review(
        job,
        scope,
        dict(status="DENIED", source=digest(raw)),
        obs,
        item["operation"],
        item["request"],
        item["query"],
        denial=item["code"],
        returned_rows=0,
    )


def connector(job):
    rec = load("worker-receipt", BUNDLE)
    assert rec["case"] == job["case"] == "OG037" and rec["seal"] == manifest
    assert rec["matrix"] == sha(RUN.parent / "optimized-primary.jsonl") and rec[
        "probe"
    ] == sha(ROOT / "mcp_worker/probe.js")
    calls = rec["calls"]
    (idx,) = [i for i, x in enumerate(calls) if x["deadline"]]
    x = calls[idx]
    assert (
        x["method"] == "tools/call"
        and x["name"] == "get_reference"
        and x["error"] == "TimeoutError"
        and x["aborted"]
        and "status" not in x
    )
    assert (
        all(rec["result"].values()) and calls[0]["status"] == calls[-1]["status"] == 401
    )
    (recovered, *_) = [
        item
        for item in calls[idx + 1 :]
        if item["status"] == 200 and item.get("name") == x["name"]
    ]
    # OAuth transport principal only. No claim of an Agent or a server-side timeout.
    return dict(
        score="NOT_EVALUATED",
        transport="TIMEOUT",
        evidence=digest(rec),
        request=rec["id"],
        recovery=recovered["request"],
        reason="Client deadline verified, no Snowflake connector execution query for the timeout",
    )


def evaluate():
    from statistics import median

    decisions = load("reviews", BUNDLE)
    assert (
        digest(decisions)
        == "848adeccd4660e39134a1bb1808325a33860d2aa96d124a77ea92cbf43bee4ea"
    )
    scores = {}
    times = []
    for job, r in [*entries("primary15fa"), *entries("primary15fb"), *turns()]:
        k = job["case"]
        assert k not in scores
        scores[k] = grade_route(job, r, decisions)
        if "elapsed" in r["response"]:
            times.append(r["response"]["elapsed"])
    denials = load("primarydeny15f")
    for j in jobs:
        if j["role"] == "restricted":
            scores[j["case"]] = negative(j, denials)
        if j["case"] == "OG037":
            scores[j["case"]] = connector(j)
    assert set(scores) == set(cases) and len(scores) == 60 and len(times) == 46
    requests = [s["request"] for s in scores.values() if "request" in s]
    assert len(requests) == len(set(requests))
    print("Scores", Counter(s["score"] for s in scores.values()))
    print(
        "Consumer proofs",
        sum("verified_trace" in s for s in scores.values()),
        "SQL",
        sum(s.get("sql", 0) for s in scores.values()),
        "numeric",
        Counter(s["numeric"] for s in scores.values() if "numeric" in s),
    )
    print(
        "Single-turn seconds",
        median(times),
        sorted(times)[43],
        "restricted denied",
        len(denials["results"]),
    )
    print(
        "Development failures",
        [
            k
            for k, v in scores.items()
            if v["score"] != "PASS" and cases[k]["split"] == "development"
        ],
    )
    out = dict(
        matrix=digest(jobs),
        harness=harness,
        seal=manifest,
        reviews=digest(decisions),
        cases=scores,
    )
    target = BUNDLE / ("scored-" + digest(out)[:16] + ".json")
    if target.exists():
        assert load(target.stem, BUNDLE) == out
    else:
        target.open("x").write(json.dumps(out, sort_keys=True, indent=2))
    print(target.name, digest(out))
    return scores


if __name__ == "__main__":
    evaluate()
