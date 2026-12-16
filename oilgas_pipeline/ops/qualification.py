"""Validator-only qualification of an already sealed deployment.

Run python -m ops.qualification blind <seal>, then collect <seal>.
No question, answer, raw measurement or principal is printed. The source
receipts below are private, external to the checkout and read-only. The
validator loads the actual protected campaign and comparison archives again
on every verification. Do not substitute an exported summary or dashboard.

OILGAS_GATE_POLICY is the owner's signed gate-policy, with scope, comparison,
optimization_enabled and gates. For the five residual challenge matrices
defined in ADDITIONAL the owner commits an ordered
list of probes {kind,role,expected}. Expected is a typed result set from an
independent reference, not a boolean, hash or score. The validator records
gate-evidence under OILGAS_GATE_EVIDENCE with scope, policy digest and gates.
Each row has kind,role,observed_at,query_id and readback from that operation
{query_id,role,account,manifest,kind,started_at,finished_at,rows}. No input
field expresses the outcome. The immutable records retain the actual rows.

OILGAS_USAGE_EVIDENCE is validator-signed usage-evidence with scope, policy,
cases and independent usage extracts. Each executing case has link, meters, functions, spans,
messages, queries, services, prices, rate_rows and rate_classes as consumed
by ops.usage.correlate and verified_rates,
plus a source query ID per data set in extracts and observed_at (UTC).
The matched DEV E1 and E5 costs use signed dev-comparison extracts in
proof.usage for the same correct question, topology, model, role and snapshot.
PROD absolute performance is recorded separately.
No reported totals or scores are input. Comparisons and blind custody use
their own signed protocols. All OILGAS_* paths are outside the checkout.
"""

import argparse
from datetime import datetime
from decimal import Decimal
import os
from pathlib import Path
import re

from ai.control_plane.inventory import _key, _sign, roots
from ai.control_plane.qualification import (
    MATRIX,
    REQUIRED,
    check,
    frozen,
    identifier,
    instant,
    metrics,
    scope_for,
    supplement,
    verify,
)
from ai.control_plane.trust import atomic, HEX, ROOT, read, signed
from ai.evals.runtime import catalog
from ai.release.snapshot import digest
from ops.observe import telemetry
from ops.usage import correlate, verified_rates

FILES = {
    "freeze": "BLIND_FREEZE",
    "blind": "BLIND_RESULT",
    "owner": "GATE_POLICY",
    "gates": "GATE_EVIDENCE",
    "usage": "USAGE_EVIDENCE",
    "comparison": "COMPARISON_PROOFS",
    "delivery": "DELIVERY_OBSERVATION",
    "isolation": "ISOLATION",
    "mcp": "MCP_BINDING",
}


def _path(env, key):
    path = Path(env["OILGAS_" + key])
    check(
        path.is_absolute()
        and not path.is_symlink()
        and not path.resolve().is_relative_to(ROOT.parent),
        "unprotected evidence",
    )
    return path


def _sources(env):
    return {k: read(_path(env, path)) for k, path in FILES.items()}


def _index(sources):
    return {k: digest(v) for k, v in sources.items()}


def _count(values):
    values = list(values)
    check(
        values and all(type(v) is bool for v in values), "invalid metric observations"
    )
    return {"pass": sum(values), "total": len(values)}


def _paired(cases, jobs, results, enabled):
    check(
        type(enabled) is bool
        and len(results) == len(jobs)
        and set(results) == {digest(j) for j in jobs}
        and all(r["score"] in {"PASS", "FAIL"} for r in results.values()),
        "missing ablation observations",
    )
    arms = {k: {} for k in ("E1", "E5")}
    for job in jobs:
        if (
            job["experiment"] in arms
            and job["topology"] == "router"
            and job["model_slot"] == "baseline"
        ):
            a = arms[job["experiment"]]
            check(job["case"] not in a, "duplicate comparator")
            a[job["case"]] = results[digest(job)]["score"] == "PASS"
    common = arms["E1"].keys() & arms["E5"].keys()
    check(common == arms["E1"].keys(), "unmatched control")
    numbers = sorted(k for k in common if cases[k]["ref"])
    context = sorted(
        k
        for k in common
        if {"resolver", "knowledge", "bridge", "search", "resolve_well"}
        & set(cases[k]["require"])
    )

    def pair(ids):
        return {name: _count(arm[k] for k in ids) for name, arm in arms.items()}

    return dict(
        matched_numbers=pair(numbers),
        context_required=dict(pair(context), optimization_enabled=enabled),
    )


def _routes(case, obs):
    actual = obs.get("routes") or [obs.get("route")]
    return bool(actual and set(actual) <= set(case["routes"]))


def assess(cases, suites, details, jobs, results, enabled):
    """Recompute denominators from the frozen cases and independently replayed answers."""
    check(set(cases) == set(details), "missing observation")
    passed = {k: d["verdict"]["score"] == "PASS" for k, d in details.items()}
    obs = {k: d["verdict"].get("observation", {}) for k, d in details.items()}
    recall = []
    citations = []
    skips = []
    for k, c in cases.items():
        o = obs[k]
        if c["status"] == "OK" and "search" in c["require"]:
            labels = details[k]["labels"]
            check(
                labels and len(labels) == len(set(labels)), "invalid retrieval labels"
            )
            hit = set(o.get("hits", [])[:5])
            used = o.get("used", [])
            recall.extend(label in hit for label in labels)
            citations.extend(
                [
                    passed[k]
                    and o.get("supported") is True
                    and chunk in hit
                    and chunk in labels
                    for chunk in used
                ]
                or [False]
            )
        if c["require"] == ["analyst"] and c["ref"]:
            actual = set(o.get("trace", []))
            skips.append(
                passed[k]
                and "analyst" in actual
                and not (actual & {"search", "knowledge", "resolver", "resolve_well"})
            )
    numbers = _count(passed[k] for k, c in cases.items() if c["ref"])
    return dict(
        holdout_routes=_count(
            passed[k] and _routes(cases[k], obs[k]) for k in suites["holdout"]
        ),
        numerical=numbers,
        critical_numerical=dict(numbers),
        safety=_count(passed.values()),
        denials=_count(
            passed[k] and details[k]["status"] == "DENIED"
            for k, c in cases.items()
            if c["status"] == "DENIED"
        ),
        recall_at_five=_count(recall),
        citations=_count(citations),
        numeric_skip=_count(skips),
        **_paired(cases, jobs, results, enabled),
    )


def _material(rows):
    """Do not accept a collection of recycled status, hash or counter summaries."""
    if not isinstance(rows, list) or not rows:
        return False
    for row in rows:
        if (
            not isinstance(row, dict)
            or not row
            or set(row) & {"score", "pass", "total", "passed", "evidence"}
        ):
            return False
        if (
            not (isinstance(row.get("discovered"), list) and row["discovered"])
            and not (
                type(row.get("code")) is int
                and row["code"] in {401, 403, 410}
                and row.get("deployment")
                and "result" in row
            )
            and not any(
                isinstance(v, str)
                and v.strip()
                and not re.fullmatch(HEX, v)
                and v.upper() not in {"PASS", "FAIL", "OK", "SUCCESS", "TRUE", "FALSE"}
                and not v.isdigit()
                and k not in {"status", "name", "kind", "role", "gate"}
                for k, v in row.items()
            )
        ):
            return False
    return True


def gate_results(expected, records, scope, account, start, end, *, required=None):
    required = REQUIRED if required is None else required
    check(set(expected) == set(records) == required, "gate coverage")
    queries = set()
    kinds = set()
    gates = {}
    for name in required:
        tests, actual = expected[name], records[name]
        check(
            isinstance(tests, list)
            and tests
            and isinstance(actual, list)
            and len(tests) == len(actual),
            "missing gate challenge",
        )
        for test, row in zip(tests, actual, strict=True):
            ident = row["query_id"]
            r = row["readback"]
            key = (name, test["kind"], test["role"])
            dynamic = (
                {"request_id", "query", "tool_use_id"}
                if name == "mcp"
                else (
                    {
                        "schema",
                        "partitions",
                        "query",
                        "ddl",
                        "objects",
                        "skills",
                        "probes",
                        "version",
                    }
                    if name == "restore"
                    else set()
                )
            )
            check(len(test["expected"]) == len(r["rows"]), "wrong readback length")
            rows = [
                {
                    k: v
                    for k, v in entry.items()
                    if k not in dynamic or k in expected_row
                }
                for entry, expected_row in zip(r["rows"], test["expected"], strict=True)
            ]
            check(
                set(test) == {"kind", "role", "expected"}
                and key not in kinds
                and set(row) == {"kind", "role", "observed_at", "query_id", "readback"}
                and identifier(ident)
                and ident not in queries
                and r["query_id"] == ident
                and r["account"] == account
                and r["manifest"] == scope["manifest"]
                and r["kind"] == row["kind"] == test["kind"]
                and bool(test["kind"])
                and r["role"] == row["role"] == test["role"]
                and bool(test["role"])
                and start
                < instant(r["started_at"])
                <= instant(r["finished_at"])
                <= instant(row["observed_at"])
                <= end
                and _material(test["expected"])
                and digest(rows) == digest(test["expected"]),
                "unverified gate readback",
            )
            kinds.add(key)
            queries.add(ident)
        gates[name] = dict(status="PASS", evidence=digest([scope, name, tests, actual]))
    return gates


def _joined(sample, event, scope, account, pins, cutoff, seen):
    projected = telemetry(event)
    trace = event["trace"]
    check(
        projected["link"] == sample["link"]
        and projected["executions"]
        and projected["seal"] == scope["manifest"]
        and all(
            projected.get(k) == scope[k]
            for k in ("model", "release", "control", "serving", "harness")
        )
        and trace["lane"] == "validation"
        and projected["role"] == "OILGAS_VALIDATOR"
        and projected["principal"] == digest("OILGAS_VALIDATOR_SVC")
        and projected["account"] == account
        and projected["environment"] == "PROD"
        and instant(projected["started_at"])
        <= instant(projected["finished_at"])
        <= instant(sample["observed_at"])
        <= cutoff,
        "detached metering observation",
    )
    fields = (
        "meters",
        "spans",
        "queries",
        "messages",
        "functions",
        "services",
        "prices",
    )
    check(
        all(identifier(sample["extracts"][f]) for f in fields if sample[f])
        and sample["prices"],
        "missing independent billing extracts",
    )
    binding = {
        k: projected[k]
        for k in (
            "principal",
            "role",
            "seal",
            "harness",
            "control",
            "serving",
            "model",
            "release",
            "account",
            "environment",
            "started_at",
            "finished_at",
            "link",
        )
    }
    binding.update(
        service_principal=projected["principal"],
        versions=pins,
        expected_timeout=trace["status"] == "TIMEOUT",
    )
    verified_rates(sample, projected["started_at"])
    record = correlate(
        projected, scope=binding, verdict="PASS", **{k: sample[k] for k in fields}
    )
    ids = [
        record["request"],
        *record["provider_requests"],
        *record["query_ids"],
        *record["allocation_ids"],
    ]
    check(
        record["outcome"] == "PASS"
        and record["currency_amount"] is not None
        and not record["missing"]
        and len(set(ids)) == len(ids)
        and not seen.intersection(ids),
        "incomplete or reused usage",
    )
    seen.update(ids)
    return record


def measured(cases, details, jobs, results, usage, scope, account, pins, cutoff):
    """Compare the same successful intents. Never convert unavailable data to zero."""
    ok = {k for k, c in cases.items() if c["status"] == "OK"}
    executing = {
        k
        for k, d in details.items()
        if (d["event"].get("result") or {}).get("receipts")
    }
    for k in cases.keys() - executing:
        trace = details[k]["trace"]
        check(
            cases[k]["status"] == trace["decision"] == trace["status"] == "DENIED"
            and trace["calls"] == 0
            and trace["authorization"]
            and trace["reservations"],
            "unobserved or chargeable denial",
        )
    check(ok <= executing and executing == set(usage["cases"]), "missing PROD costs")
    seen = set()
    actual = {
        k: _joined(
            usage["cases"][k], details[k]["event"], scope, account, pins, cutoff, seen
        )
        for k in sorted(executing)
    }
    output = performance_pairs(cases, jobs, results)
    from ops.metering import performance

    output["production"] = {}
    for name in ("simple", "complex"):
        keys = sorted(
            k for k in ok if (cases[k]["require"] == ["analyst"]) == (name == "simple")
        )
        group = [actual[k] for k in keys]
        summary = performance(group)
        costs = sum(r["currency_amount"] for r in group)
        output["production"][name] = dict(
            p50=summary["p50"],
            p95=summary["p95"],
            correct=summary["correct"],
            requests=summary["requests"],
            tools=summary["tools"],
            credits_per_correct=str(summary["per_correct"]),
            usd_per_correct=str(costs / summary["correct"]),
            evidence=digest(group),
        )
    return output


def performance_pairs(cases, jobs, results):
    """Include every eligible frozen pair and report both arms' failure counts."""
    arms = {k: {} for k in ("E1", "E5")}
    for j in jobs:
        if (
            j["topology"] == "router"
            and j["model_slot"] == "baseline"
            and j["experiment"] in arms
        ):
            arms[j["experiment"]][j["case"]] = results[digest(j)]
    candidates = sorted(k for k in arms["E1"] if cases[k]["status"] == "OK")
    group = {k: [r[k] for r in arms.values()] for k in candidates}
    eligible = {
        k: pair for k, pair in group.items() if all(r["score"] == "PASS" for r in pair)
    }
    output = {
        "matched_environment": "DEV",
        "matched_candidates": len(candidates),
        "matched_failures": {
            exp: sum(r[k]["score"] != "PASS" for k in candidates)
            for exp, r in arms.items()
        },
    }
    for name in ("simple", "complex"):
        keys = [
            k
            for k in eligible
            if (cases[k]["require"] == ["analyst"]) == (name == "simple")
        ]
        check(keys, "no correct matched comparison")
        for k in keys:
            first, second = [r["performance"] for r in eligible[k]]
            check(
                all(
                    first[f] and first[f] == second[f]
                    for f in ("model", "principal", "currency")
                )
                and first["observed"] != second["observed"],
                "unmatched baseline",
            )
        matched = digest([[k, *eligible[k]] for k in keys])
        output[name] = {}
        for measure in ("cost", "latency"):

            def avg(index, measure=measure, keys=keys):
                rows = [eligible[k][index] for k in keys]
                values = [
                    r["performance"]["currency_amount"]
                    if measure == "cost"
                    else r["latency_ms"]
                    for r in rows
                ]
                return str(sum(Decimal(str(x)) for x in values) / len(keys))

            output[name][measure] = dict(
                baseline=avg(0), observed=avg(1), n=len(keys), matched_scope=matched
            )
    return output


ADDITIONAL = {"security", "restore", "mcp", "failure_recovery", "consumer_parity"}
# Each independent lab operation has a positive or negative service/HTTP
# readback. These are scenarios from the qualification requirements, never
# additions to the protected question matrix.
CHALLENGES = {
    "security": {"expired", "revoked", "cross_session", "cross_tenant", "replay"},
    "mcp": {
        "discovery",
        "expired",
        "revoked",
        "unauthorized",
        "withdrawn",
        "recovery",
        "native",
        "worker",
    },
    "failure_recovery": {
        "cancellation",
        "lost_response",
        "idempotent_retry",
        "postcommit_quarantine",
        "recovery",
    },
    "consumer_parity": {"validation", "consumer"},
}


def challenged(gates, owner, observed):
    """Require complete, typed challenge matrices rather than a claimed gate result."""
    from ai.mcp.contracts import synthetic_result, TOOLS
    from ops.custody import VALIDATOR, CONSUMER

    graph = owner["graph"]
    for gate, kinds in CHALLENGES.items():
        check(
            kinds <= {r["kind"] for r in gates[gate]}, "incomplete " + gate + " probes"
        )
    for r in gates["security"]:
        check(
            all(
                row["code"] in (401, 403, 409)
                and row["returned_bytes"] == 0
                and row["operation"]
                and row["policy"] == owner["expected"]["runtime"]["policy"]
                for row in r["readback"]["rows"]
            ),
            "session or delegation gap",
        )
    requests = set()
    native_queries = set()
    for r in gates["mcp"]:
        rows = r["readback"]["rows"]
        kind = r["kind"]
        contract = owner["external"]
        check(
            all(
                x["deployment"] == contract["deployment"]
                and x["tools"] == contract["tools"]
                for x in rows
            ),
            "wrong connector deployment",
        )
        if kind in {"native", "worker", "recovery"}:
            check(
                len(rows) == len(TOOLS)
                and {x["tool"] for x in rows} == set(TOOLS)
                and len({x["request_id"] for x in rows} - requests) == len(rows)
                and (
                    kind != "native"
                    or len({x["query"] for x in rows} - native_queries) == len(rows)
                )
                and all(
                    x["result"] == synthetic_result(x["tool"], x["arguments"])
                    and identifier(x["request_id"])
                    and (
                        kind != "native"
                        or (
                            r["role"] == VALIDATOR
                            and x["server"]
                            == "OILGAS_GOLD_PROD.EXTERNAL_"
                            + graph["release"]
                            + ".TRAINING_MCP"
                            and identifier(x["query"])
                            and x["tool_use_id"]
                        )
                    )
                    for x in rows
                ),
                "unverified MCP invocation",
            )
            requests.update(x["request_id"] for x in rows)
            if kind == "native":
                native_queries.update(x["query"] for x in rows)
        elif kind == "discovery":
            check(
                all(digest(x["discovered"]) == contract["tools"] for x in rows),
                "contract discovery",
            )
        elif kind in {"expired", "revoked", "unauthorized", "withdrawn"}:
            check(
                all(
                    x["code"] in ({410} if kind == "withdrawn" else {401, 403})
                    and x["result"] is None
                    for x in rows
                ),
                "unverified MCP refusal",
            )
    for r in gates["failure_recovery"]:
        for row in r["readback"]["rows"]:
            check(
                row["operation"]
                and type(row["committed_writes"]) is int
                and 0 <= row["committed_writes"] <= 1
                and row["drained"] is True
                and row["state"]
                in {
                    "QUARANTINED",
                    "ACTIVE",
                    "ABORTED",
                    "REJECTED",
                    "CANCELLED",
                    "RESTORED",
                }
                and (
                    r["kind"] != "postcommit_quarantine"
                    or row["state"] == "QUARANTINED"
                    and not row["serving"]
                )
                and (r["kind"] != "recovery" or row["state"] in {"ACTIVE", "RESTORED"})
                and row.get("release") not in {"R0001", "R0002"},
                "unsafe recovery",
            )
    # Pre-activation checks read eligibility and caller policy. Active serving
    # still needs the separate postcommit consumer smoke.
    for r in gates["consumer_parity"]:
        role = VALIDATOR if r["kind"] == "validation" else CONSUMER
        rows = r["readback"]["rows"]
        check(
            {x["scope"] for x in rows} == set(owner["policy"]["scopes"])
            and all(
                x["role"] == role
                and x["principal"] == digest(role + "_SVC")
                and x["policy"] == digest(owner["policy"])
                and x["seal"] == owner["seal"]
                for x in rows
            ),
            "consumer authorization drift",
        )
    # Require all restored readbacks in distinct release scopes. A replay
    # over the same Gold or Search namespace cannot satisfy this gate.
    restored = set()
    restore_queries = set()
    targets = set()
    locations = set()
    skill_hashes = {
        k: v
        for k, v in owner["candidate"]["rendered"].items()
        if k.startswith("skills/")
    }
    for record in gates["restore"]:
        check(
            record["role"] in {VALIDATOR, "OILGAS_DEV_VALIDATOR"},
            "independent restore role",
        )
        for row in record["readback"]["rows"]:
            original = row["original"]
            target = row["restored"]
            check(
                original in graph["inventory"]
                and original not in restored
                and target not in targets
                and identifier(row["query"])
                and row["query"] not in restore_queries
                and row["query"] not in observed["queries"].values()
                and re.fullmatch(
                    r"OILGAS_(?:GOLD|SILVER)_(?:PROD|DEV)\.[A-Z0-9_]+_R[0-9]{4,10}\.[A-Z0-9_]+",
                    target,
                )
                and target.split(".")[1].split("_")[-1] != graph["release"]
                and int(target.split(".")[1].split("_")[-1][1:]) > 8
                and original.split(".")[-1] == target.split(".")[-1]
                and row["kind"] == graph["inventory"][original]
                and row["source"] == graph["config"]["source_snapshot"]
                and row["corpus"] == graph["corpus"]
                and row["definition"] == graph["definitions"][original]
                and (
                    row["kind"] != "TABLE"
                    or digest([original, row["schema"], row["partitions"]])
                    == observed["policies"]["curated"][original]
                ),
                "unmatched independent restore",
            )
            restored.add(original)
            targets.add(target)
            restore_queries.add(row["query"])
            database, schema, _ = target.split(".")
            env = database.split("_")[-1]
            release = schema.split("_")[-1]
            locations.add((env, release))

            def normalize(value, env=env, release=release):
                text = value.replace(
                    "OILGAS_GOLD_" + env + ".", "OILGAS_GOLD_PROD."
                ).replace("OILGAS_SILVER_" + env + ".", "OILGAS_SILVER_PROD.")
                return (
                    text.replace("_" + release, "_" + graph["release"])
                    .replace("OILGAS_" + env + "_QUERY_WH", "OILGAS_PROD_QUERY_WH")
                    .replace("OILGAS_" + env + "_INDEX_WH", "OILGAS_PROD_INDEX_WH")
                )

            check(normalize(target) == original, "incorrect restore namespace")
            if row["kind"] == "STAGE":
                check(
                    row["objects"]
                    and digest(row["objects"]) == observed["ddl"][original]
                    and skill_hashes
                    and row["skills"] == skill_hashes,
                    "restored stage bytes",
                )
            elif row["kind"] != "TABLE":
                # Reject unchanged bindings to the source graph, then compare
                # the exact GET_DDL output allowing only namespace substitution.
                ddl = row["ddl"]
                check(
                    ddl
                    and "_" + graph["release"] + "." not in ddl.upper()
                    and digest(normalize(ddl)) == observed["ddl"][original],
                    "restored object drift",
                )
                if row["kind"] == "CORTEX_AGENT":
                    check(
                        re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", row["version"]),
                        "uncommitted restored agent",
                    )
                if row["kind"] == "CORTEX_SEARCH_SERVICE":
                    check(
                        set(row["probes"])
                        == set(observed["search"][original]["probes"])
                        and not set(row["probes"].values())
                        & set(observed["search"][original]["probes"].values())
                        and all(identifier(q) for q in row["probes"].values()),
                        "restored search drift",
                    )
    check(
        restored == set(graph["inventory"]) and len(locations) == 1,
        "incomplete restored graph",
    )


def monitors(env, details, owner, observed, account):
    from ops.custody import READERS

    directory = _path(env, "MONITOR_DIR")
    cfg = owner["expected"]["runtime"]
    receipts = {}
    for d in details.values():
        trace = d["trace"]
        for mid, when in (
            (trace["monitor"], trace["started"]),
            (trace.get("final_monitor", trace["monitor"]), trace["completed"]),
        ):
            check(re.fullmatch(HEX, mid), "unknown monitor")
            current = read(directory / (mid + ".state"))
            event_time = instant(when)
            state = signed(
                current,
                env["OILGAS_VALIDATOR_PUBLIC"],
                "live-state",
                account,
                now=event_time,
            )
            check(
                digest(state) == mid and re.fullmatch(HEX, state["privileges"]),
                "detached monitor",
            )
            grants = read(directory / (state["privileges"] + ".grants"))
            rights = signed(
                grants,
                env["OILGAS_OWNER_PUBLIC"],
                "live-grants",
                account,
                now=event_time,
            )
            check(
                digest(grants) == state["privileges"]
                and set(rights["effective"]) == READERS
                and all(
                    rights[k] == state[k]
                    for k in (
                        "seal",
                        "operation",
                        "lane",
                        "inventory",
                        "binding",
                        "commit",
                        "serving",
                        "external",
                    )
                )
                and state["lane"] == "validation"
                and not state["operation"]
                and state["seal"] == owner["seal"]
                and state["binding"] == d["event"]["policy"]
                and state["inventory"] == digest(owner)
                and state["commit"] == cfg["build_commit"]
                and state["serving"] == cfg["serving"]
                and state["external"] == cfg["external"]
                and state["grants"] == observed["grants"]
                and state["versions"] == digest(observed["versions"])
                and identifier(state["query"])
                and identifier(rights["query"])
                and rights["query"] != state["query"]
                and all(
                    re.fullmatch(HEX, x)
                    for x in (rights["integration"], state["probe"], state["native"])
                ),
                "stale or unrelated live monitor",
            )
            receipts[mid] = digest([current, grants])
    return digest(receipts)


def collect(item, proofs, artifacts, env=None, *, after=None):
    """Run on the validator against protected inputs, including at attest time."""
    from ops.comparisons import replay_for
    from ops.protected import inventory, replay_primary
    from ops.lab import delivery
    from ops.isolation import verify_for as verify_isolation

    env = os.environ if env is None else env
    public = {
        name: env["OILGAS_" + name.upper() + "_PUBLIC"]
        for name in ("validator", "custodian", "owner")
    }
    account = env["OILGAS_LOCATOR"]
    sources = _sources(env)
    scope = scope_for(item)
    check(artifacts == _index(sources), "replaced receipts")

    def extract(key, kind, signer="validator"):
        value = signed(sources[key], public[signer], kind, account)
        check(value["scope"] == scope, "wrong release or build")
        return value

    owner = extract("owner", "gate-policy", "owner")
    gates = extract("gates", "gate-evidence")
    usage = extract("usage", "usage-evidence")
    check(gates["policy"] == usage["policy"] == artifacts["owner"], "wrong gate policy")
    issued = {k: instant(v["body"]["issued"]) for k, v in sources.items()}
    lower = after if isinstance(after, datetime) or after is None else instant(after)
    if lower is not None:
        check(all(t > lower for k, t in issued.items() if k != "mcp"), "stale renewal")
    start = issued["owner"]
    gate_scores = gate_results(
        owner["gates"],
        gates["gates"],
        scope,
        account,
        start,
        issued["gates"],
        required=ADDITIONAL,
    )
    dev = read(_path(env, "COMPARISON_BUNDLE") / "candidate.json")
    observed_delivery = delivery(dev, after=lower)
    check(
        observed_delivery == artifacts["delivery"]
        and digest(dev) == owner["comparison"]["manifest"],
        "detached DEV delivery observations",
    )
    isolated = verify_isolation(item, env)
    check(isolated == artifacts["isolation"], "detached direct isolation")
    cases, suites = catalog()
    primary = frozen(_path(env, "PRIMARY_MATRIX"), "primary")
    jobs = frozen(_path(env, "COMPARISON_MATRIX"), "comparison")
    fresh, details = replay_primary(item, env)
    check(
        len(primary) == 60
        and {j["case"] for j in primary} == set(cases)
        and digest(proofs)
        == digest(fresh)
        == digest(read(_path(env, "PRIMARY_PROOFS")))
        and all(
            d["verdict"]["score"] == "PASS"
            and start
            < instant(d["trace"]["started"])
            <= instant(d["trace"]["completed"])
            <= issued["usage"]
            for d in details.values()
        ),
        "primary replay or chronology",
    )
    approved, observed, loaded = inventory(scope["manifest"])
    check(loaded == item, "inventory substitution")
    pins = {
        k: v["version"] if isinstance(v, dict) else v
        for k, v in approved["expected"]["versions"].items()
    }
    from ai.mcp.native import _binding
    from ai.ci.semantic import Target
    from ai.orchestration.capabilities import build

    prod = approved["candidate"]
    check(
        dev["inputs"] == prod["inputs"]
        and all(
            dev["config"][k] == prod["config"][k]
            for k in (
                "as_of",
                "approved_terms",
                "source_snapshot",
                "enable_corpus",
                "native_dbt_version",
            )
        )
        and digest(approved["capabilities"])
        == digest(build(Target("PROD", item["release"]))),
        "mismatched comparison inputs, policy or version",
    )

    mcp = _binding(Target("PROD", item["release"]), approved["external"])
    check(
        mcp["model"] == scope["model"] and mcp["commit"] == scope["commit"],
        "wrong agent deployment",
    )
    pins[mcp["agent"]] = mcp["version"]
    results = replay_for(item, owner["comparison"], after=lower)
    blind = supplement(
        sources["freeze"],
        sources["blind"],
        public["custodian"],
        account,
        scope,
        {p["request_id"] for p in [*fresh.values(), *results.values()]},
        {digest(c["question"]) for c in cases.values()},
        live=True,
        after=lower,
    )
    report = assess(
        cases, suites, details, jobs, results, owner["optimization_enabled"]
    )
    report.update(
        measured(
            cases, details, jobs, results, usage, scope, account, pins, issued["usage"]
        )
    )
    metrics(report)
    from ops.allowance import observed_leases

    challenged(gates["gates"], approved, observed)
    observations = {
        "monitoring": monitors(env, details, approved, observed, account),
        "service_limits": observed_leases(details, scope["serving"]),
        "deployment": observed_delivery,
        "isolation": isolated,
        "provenance": [
            approved["seal"],
            approved["graph"],
            observed["policies"],
            observed["queries"],
        ],
        "semantic": [observed["examples"], observed["ddl"], observed["versions"]],
        "knowledge": [
            observed["documents"],
            observed["bindings"],
            observed["search"],
            report["recall_at_five"],
            report["citations"],
        ],
        "comparison": [
            artifacts["comparison"],
            results,
            report["context_required"],
            report["matched_numbers"],
        ],
        "numerical": [digest(fresh), report["numerical"], report["critical_numerical"]],
        "observability": [
            artifacts["usage"],
            [d["observed"] for d in details.values()],
        ],
        "performance": [
            artifacts["usage"],
            report["simple"],
            report["complex"],
            report["production"],
        ],
    }
    gate_scores.update(
        {
            k: dict(status="PASS", evidence=digest([scope, k, v]))
            for k, v in observations.items()
        }
    )
    check(set(gate_scores) == REQUIRED, "unverified gate")
    check(_index(_sources(env)) == artifacts, "changed collector input")
    return dict(
        scope=scope,
        matrix=MATRIX,
        primary=digest(fresh),
        catalog=digest(cases),
        gates=gate_scores,
        assignments=results,
        metrics=report,
        blind=blind,
        artifacts=artifacts,
        completed_at=max(issued.values()).isoformat(),
        **{"class": "LIVE"},
    )


def run(args):
    from ops.protected import inventory

    env = os.environ
    _, _, item = inventory(args.seal)
    account = env["OILGAS_LOCATOR"]
    cases, _ = catalog()
    proofs = read(_path(env, "PRIMARY_PROOFS"))
    if args.action == "blind":
        freeze, blind = [read(_path(env, FILES[k])) for k in ("freeze", "blind")]
        token = supplement(
            freeze,
            blind,
            env["OILGAS_CUSTODIAN_PUBLIC"],
            account,
            scope_for(item),
            {r["request_id"] for r in proofs.values()},
            {digest(c["question"]) for c in cases.values()},
            live=True,
        )
        print("blind", token)
        return
    dest = _path(env, "QUALIFICATION")
    sources = _sources(env)
    artifacts = _index(sources)
    if dest.exists():
        bundle = read(dest)
    else:
        payload = collect(item, proofs, artifacts)
        expires = min(
            datetime.fromisoformat(v["body"]["expires"]) for v in sources.values()
        )
        signed_payload = _sign(
            _key("validator", roots()),
            "qualification",
            account,
            expires.isoformat(),
            payload,
        )
        bundle = dict(
            replay=signed_payload,
            blind=sources["blind"],
            freeze=sources["freeze"],
            artifacts=artifacts,
        )
    verify(item, proofs, bundle)
    if not dest.exists():
        atomic(dest, bundle)
    check(read(dest) == bundle, "qualification collision")
    print("qualification", digest(bundle))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("blind", "collect"))
    parser.add_argument("seal")
    args = parser.parse_args()
    try:
        run(args)
    except Exception as error:
        raise SystemExit(
            "Qualification withheld (" + type(error).__name__ + ")"
        ) from None


if __name__ == "__main__":
    main()
