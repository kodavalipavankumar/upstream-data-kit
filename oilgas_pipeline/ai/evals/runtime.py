"""Exact-version trial runner. A transport receipt alone cannot pass a release case."""

import argparse
import os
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
    private = os.environ.get("OILGAS_VALIDATION_CATALOG")
    if private:
        path = Path(private).resolve(strict=True)
        if path.is_relative_to(DIR.parents[1]):
            raise PermissionError("keep protected questions outside the checkout")
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    cases = {row["id"]: row for row in rows}
    if private or any("question" in c and c.get("split") == "holdout" for c in rows):
        if (
            digest(cases)
            != "1bc7786ad362533cc62e330205a3fddc18dcc69940e35fe8170c11968c105c2b"
        ):
            raise ValueError("protected catalog changed")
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


# Fixed memberships for the matched DEV experiments. Each tuple has a single purpose.
# Keep the holdout cases out of tuning and run them only after the deployable configuration freezes.
ABLATION = {
    "OG002": "numeric skip control",
    "OG005": "terminology",
    "OG011": "cross-domain arithmetic",
    "OG015": "reviewed reference",
    "OG019": "ambiguity",
    "OG027": "conflicting authority",
    "OG043": "engineering interpretation",
    "OG028": "held-out numerical control",
    "OG057": "held-out terminology",
}
SHARED = ("OG002", "OG007", "OG009", "OG011", "OG014", "OG015", "OG043")
STRUCTURED = SHARED[:4]
MODEL_PAIR = ("OG002", "OG005")


def matrix(*, release=False):
    """Single pass. PROD has only the frozen primary configuration."""
    cases, suites = catalog()
    for split in ("development", "holdout"):
        for key in suites[split]:
            c = cases[key]
            configs = [("router", "E5", "baseline")]
            if not release:
                if key in ABLATION:
                    configs.extend(
                        ("router", e, "baseline") for e in CONDITIONS if e != "E5"
                    )
                elif split == "holdout" and c["ref"]:
                    configs.append(("router", "E1", "baseline"))
                if key in SHARED:
                    configs.extend(
                        (t, "E5", "baseline")
                        for t in ("flat", "toolset", "explicit", "direct")
                    )
                if key in STRUCTURED:
                    configs.extend(
                        (t, "E1", "baseline") for t in ("direct", "explicit")
                    )
                if key in MODEL_PAIR:
                    if key not in SHARED:
                        configs.append(("direct", "E5", "baseline"))
                    configs.append(("direct", "E5", "alternative"))
            for topology, e, model in configs:
                yield {
                    "case": key,
                    "split": split,
                    "rep": 1,
                    "experiment": e,
                    "topology": topology,
                    "model_slot": model,
                    "role": c["role"],
                    "prior": c.get("prior"),
                }


def validate_matrix(jobs):
    cases, suites = catalog()
    keys = {(j["case"], j["topology"], j["experiment"], j["model_slot"]) for j in jobs}
    if len(keys) != len(jobs) or any(
        j["rep"] != 1
        or j["split"] != cases[j["case"]]["split"]
        or j["role"] != cases[j["case"]]["role"]
        or j["prior"] != cases[j["case"]].get("prior")
        for j in jobs
    ):
        raise ValueError("duplicate or misbound assignment")
    expected = {(k, "router", "E5", "baseline") for k in cases}
    expected.update((k, "router", e, "baseline") for k in ABLATION for e in CONDITIONS)
    expected.update(
        (k, "router", "E1", "baseline") for k in suites["holdout"] if cases[k]["ref"]
    )
    expected.update(
        (k, t, "E5", "baseline") for k in SHARED for t in (*TOPOLOGIES, "direct")
    )
    expected.update(
        (k, t, "E1", "baseline") for k in STRUCTURED for t in ("direct", "explicit")
    )
    expected.update(
        (k, "direct", "E5", m) for k in MODEL_PAIR for m in ("baseline", "alternative")
    )
    if keys != expected:
        raise ValueError("unmatched comparisons or incomplete frozen suite")


def agent_name(job, scope, case):
    topology = job["topology"]
    if topology == "direct":
        base = case["routes"][0] + "_AGENT"
        return scope.get("entrypoints", {}).get(base, base)
    return scope.get("entrypoints", {}).get(topology, ENDPOINTS[topology])


def reusable(job, scope, receipt, raw, proof, truth, *, labels=None):
    """Only replay an exact independently proven observation, never transient authority."""
    c = catalog()[0][job["case"]]
    if (
        c["role"] != "consumer"
        or c.get("prior")
        or c["status"] != "OK"
        or "MCP" in c["routes"]
    ):
        return False
    if not all(
        scope.get(k)
        for k in (
            "model",
            "budget",
            "manifest",
            "code",
            "corpus",
            "data",
            "harness",
            "grants",
            "versions",
            "release",
            "configuration",
            "principal",
        )
    ):
        return False
    if scope["model"] == "auto" or not proof or proof.get("model") != scope["model"]:
        return False
    return assess(job, scope, receipt, raw, proof, truth, labels=labels) == "PASS"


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
        or topology not in (*TOPOLOGIES, "direct")
        or job["model_slot"] != scope.get("model_slot", "baseline")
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
    if not case.get("question"):
        raise PermissionError("protected catalog unavailable")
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
        name = agent_name(job, scope, case)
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
    if job["topology"] in (*ENDPOINTS, "direct") and "MCP" not in case["routes"]:
        name = agent_name(job, scope, case)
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
    p.add_argument(
        "--release", action="store_true", help="Primary-only frozen release suite"
    )
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    jobs = list(matrix(release=args.release))
    if not args.release:
        validate_matrix(jobs)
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
