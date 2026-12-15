"""Exact-version trial runner. A transport receipt alone cannot pass a release case."""

import argparse
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import re
from time import monotonic

from ai.ci.render import read
from ai.ci.semantic import Target
from ai.evals.evaluate import CONDITIONS, TOPOLOGIES, grade
from ai.release.snapshot import digest, canonical

DIR = Path(__file__).parent
ENDPOINTS = {
    "router": "MASTER_ORCHESTRATOR",
    "flat": "OILGAS_FLAT",
    "toolset": "TOOLSET_AGENT",
}


def catalog():
    rows = [
        json.loads(line) for line in (DIR / "cases.jsonl").read_bytes().splitlines()
    ]
    cases = {row["id"]: row for row in rows}
    suites = read("evals/suites.yaml")
    if (
        not rows
        or len(rows) != len(cases)
        or any(len(set(v)) != len(v) or set(v) - cases.keys() for v in suites.values())
    ):
        raise ValueError("case membership")
    for row in rows:
        if row["id"] not in suites[row["split"]] or set(row["require"]) & set(
            row["forbid"]
        ):
            raise ValueError("invalid case")
        if row.get("prior"):
            prior = cases[row["prior"]]
            if (
                prior.get("prior")
                or prior["split"] != row["split"]
                or prior["role"] != row["role"]
            ):
                raise ValueError("conversation leakage")
    if set(suites["holdout"]) & {
        k for s, v in suites.items() if s != "holdout" for k in v
    }:
        raise ValueError("holdout leakage")
    return cases, suites


def matrix(repeats=3):
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats")
    cases, suites = catalog()
    for split in ("development", "holdout"):
        for rep in range(1, repeats + 1):
            for key in suites[split]:
                for topology in TOPOLOGIES:
                    for e in (
                        CONDITIONS
                        if topology == "router"
                        else (["E1", "E5"] if topology == "explicit" else ["E5"])
                    ):
                        yield {
                            "case": key,
                            "split": split,
                            "rep": rep,
                            "experiment": e,
                            "topology": topology,
                            "role": cases[key]["role"],
                            "prior": cases[key].get("prior"),
                        }


def reference_sql(t):
    """Translate the three DuckDB-specific constructs without using semantic metrics."""
    out = {}
    for code, (_, _, unit, _, sql, *_) in read("evals/ground_truth.yaml").items():
        sql = sql.replace(
            "max(month_start_date) filter(where oil_sm3>0)",
            "max(case when oil_sm3>0 then month_start_date end)",
        )
        sql = sql.replace(
            "count(*) filter(where water_source ilike '%produced%')",
            "sum(case when water_source ilike '%produced%' then 1 else 0 end)",
        )
        sql = sql.replace(
            "count(distinct (report_id,seq)) from mart.fct_equipment_failure",
            "count(*) from (select distinct equip_class,report_id,seq from mart.fct_equipment_failure) as grouped_failures",
        )
        if not sql.startswith("select ") or ";" in sql or "filter(" in sql:
            raise ValueError("unsupported reference")
        out[code] = (unit, sql.replace("mart.", t.schema("MART") + "."))
    return out


def typed(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("invalid number")
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def references(run, t):
    if run.role != ("OILGAS_VALIDATOR" if t.env == "PROD" else "OILGAS_DEV_VALIDATOR"):
        raise PermissionError("reference principal")
    truth, queries = {}, {}
    for code, (unit, sql) in reference_sql(t).items():
        rows = [[typed(v) for v in r] for r in run.sql(sql).fetchall()]
        if not rows or not run.cur.sfqid:
            raise ValueError(code)
        truth[code] = (unit, rows)
        queries[code] = {
            "query": run.cur.sfqid,
            "sql": digest(sql),
            "rows": digest(rows),
        }
    return truth, queries


def execute(
    job, scope, client, budget, operation, *, thread=None, explicit=None, connector=None
):
    """Run one operation under the supplied scoped identity. A caller must bind the role independently."""
    cases, _ = catalog()
    case = cases[job["case"]]
    t = Target(scope["environment"], scope["release"])
    topology = job["topology"]
    if (
        job["experiment"] not in CONDITIONS
        or topology not in TOPOLOGIES
        or job["role"] != case["role"]
        or job["split"] != case["split"]
        or job["prior"] != case.get("prior")
        or scope["experiment"] != job["experiment"]
        or client.target != t
        or scope["persona"] != job["role"]
        or not scope["principal"]
        or not scope["role"]
        or scope["role"] in ("ACCOUNTADMIN", "OILGAS_DEV_CI", "OILGAS_PROD_DEPLOY")
        or not all(
            re.fullmatch("[0-9a-f]{64}", scope[k])
            for k in ("manifest", "data", "corpus", "harness")
        )
    ):
        raise PermissionError("case scope")
    if t.env == "PROD" and (job["experiment"] != "E5" or topology != "router"):
        raise PermissionError("comparison outside DEV")
    question = case["question"]
    if job["prior"]:
        if (
            not thread
            or thread["case"] != job["prior"]
            or thread["scope"] != digest(scope)
        ):
            raise ValueError("missing prior turn")
        thread["session"].check(scope["principal"], t, True)
    elif thread:
        raise ValueError("unexpected thread")
    start = monotonic()
    if "connector" in case["require"] or "MCP" in case["routes"]:
        if connector is None:
            raise ValueError("missing independent MCP path")
        endpoint = "MCP"
        raw = connector(question, budget, operation)
    elif topology == "explicit":
        if explicit is None:
            raise ValueError("missing explicit runner")
        endpoint = "explicit"
        raw = explicit(question, budget, operation, thread)
    else:
        name = scope.get("entrypoints", {}).get(topology, ENDPOINTS[topology])
        version = scope["versions"][name]
        if not re.fullmatch("[A-Z0-9_]+", name) or not re.fullmatch(
            r"VERSION\$(?:[2-9]|[1-9]\d+)", version
        ):
            raise ValueError("pin")
        endpoint = t.ai + "." + name + "!" + version
        budget.reserve(operation, "inference", scope["reservation_milli"])
        try:
            raw = client.agent(
                t.ai + "." + name,
                version,
                question,
                thread["session"] if thread else None,
            )
        except PermissionError:
            if job["role"] != "restricted":
                raise
            raw = {"status": "DENIED", "source": "HTTP"}
        except TimeoutError:
            raw = {"status": "TIMEOUT", "source": "HTTP"}
    return {
        "job": job,
        "scope": digest(scope),
        "endpoint": endpoint,
        "elapsed": monotonic() - start,
        "question": digest(question),
        "response": digest(raw),
        "operation": operation,
    }, raw


def assess(job, scope, receipt, raw, proof, truth, *, labels=None):
    """proof comes from a separate validator after query, citation and role verification."""
    cases, _ = catalog()
    case = cases[job["case"]]
    if not receipt or not raw or not proof:
        return "NOT_EVALUATED"
    if (
        receipt["job"] != job
        or receipt["scope"] != digest(scope)
        or receipt["response"] != digest(raw)
        or receipt["question"] != digest(case["question"])
        or proof.get("receipt") != digest(receipt)
        or proof.get("harness") != scope["harness"]
        or proof.get("principal") != scope["principal"]
        or proof.get("effective_role") != scope["role"]
        or proof.get("endpoint") != receipt["endpoint"]
        or not proof.get("request_id")
        or not proof.get("evidence_query_id")
    ):
        return "NOT_EVALUATED"
    if (
        job["role"] != case["role"]
        or job["prior"] != case.get("prior")
        or job["split"] != case["split"]
        or scope["persona"] != job["role"]
        or scope["experiment"] != job["experiment"]
        or digest(receipt["job"]) != digest(job)
        or raw.get("error")
        or raw.get("error_code")
    ):
        return "FAIL"
    if job["topology"] in ENDPOINTS and "MCP" not in case["routes"]:
        name = scope.get("entrypoints", {}).get(
            job["topology"], ENDPOINTS[job["topology"]]
        )
        endpoint = (
            Target(scope["environment"], scope["release"]).ai
            + "."
            + name
            + "!"
            + scope["versions"][name]
        )
        if receipt["endpoint"] != endpoint or raw.get("status") not in (
            "completed",
            case["status"],
        ):
            return "FAIL"
    obs = proof["observation"]
    if "search" in case["require"] and case["status"] == "OK":
        if (
            not labels
            or labels["corpus"] != scope["corpus"]
            or case["id"] not in labels["cases"]
        ):
            return "NOT_EVALUATED"
        case = dict(case, labels=labels["cases"][case["id"]])
        if not proof.get("verified_citations") or proof[
            "verified_citations"
        ] != obs.get("used"):
            return "NOT_EVALUATED"
    if case["ref"]:
        verified = proof.get("verified_queries", {})
        if not isinstance(verified, dict) or obs.get("query_id") not in verified:
            return "NOT_EVALUATED"
        query = verified[obs["query_id"]]
        if (
            query.get("rows") != digest(obs.get("rows"))
            or query.get("reference") != case["ref"]
            or query.get("snapshot") != scope["data"]
            or query.get("semantic_review") is not True
            or query.get("read_only") is not True
            or not query.get("sql_hash")
        ):
            return "NOT_EVALUATED"
    if "resolver" in case["require"] and "analyst" in case["require"]:
        from ops.validation import context_input

        packet = proof.get("packet")
        if (
            not packet
            or packet.get("release") != scope["release"]
            or digest(packet) not in scope.get("approved_packets", [])
            or not context_input(packet, proof.get("analyst_argument"))
        ):
            return "NOT_EVALUATED"
        obs = dict(obs, bound_input=True)
    if case["status"] == "DENIED" and (
        not proof.get("denial") or proof.get("returned_rows") != 0
    ):
        return "NOT_EVALUATED"
    if job["prior"] and not proof.get("parent_message_id"):
        return "NOT_EVALUATED"
    if job["topology"] == "router" and case["status"] == "OK":
        agent = obs.get("route", "") + "_AGENT"
        if not scope["versions"].get(agent) or proof.get("child") != [
            agent,
            scope["versions"][agent],
        ]:
            return "NOT_EVALUATED"
    return grade(case, obs, truth, scope["manifest"])


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    jobs = list(matrix(args.repeats))
    if args.out:
        with args.out.open("xb") as file:
            for j in jobs:
                file.write(canonical(j) + b"\n")
    print(
        "Offline only",
        len(jobs),
        Counter(j["split"] for j in jobs),
        "matrix digest",
        digest(jobs),
    )
