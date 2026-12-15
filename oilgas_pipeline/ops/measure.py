"""Measure campaign receipts. Keep observed tool use distinct from semantic acceptance."""

from collections import Counter, defaultdict
import json
from statistics import median
from ai.ci.semantic import Target
from ai.evals.runtime import catalog
from ai.release.snapshot import digest
from ops.experiments import assignments, tasks
from ops.session import OUT
from ops.traces import route_proof


def tools(response):
    seen = []
    for block in response["content"]:
        if block["type"] != "tool_result":
            continue
        result = block["tool_result"]
        seen.append(result["name"])
        if result["type"] == "agent_router":
            for part in result["content"]:
                seen.extend(
                    x["name"] for x in part.get("json", {}).get("tool_uses", [])
                )
    return seen


def compare(development, held, *, archived_inputs=None):
    """Historical transport analysis only. Never dispatch retired explicit plans."""

    def inputs(i, j):
        if j["topology"] != "explicit":
            return [(agent, digest(question)) for agent, question in tasks(j)]
        if (development, held) != ("matched15k", "held15n") or digest(
            archived_inputs
        ) != "31c92392a778c1d05a5ddf8e53df58088fb79e88559af8b1bb90917b136cf5ae":
            raise ValueError("unverified historical explicit inputs")
        items = archived_inputs[str(i)]
        return [items[str(k)] for k in range(len(items))]

    t = Target("DEV", "R0002")
    jobs = assignments()
    cases, _ = catalog()
    calls = {}
    stats = defaultdict(list)
    matched = {}
    baseline = None
    for batch, split in ((development, "development"), (held, "holdout")):
        evidence = json.loads((OUT / (batch + "-evidence.json")).read_bytes())
        pins = evidence["versions"]
        scope = (pins, evidence["rights"], evidence["matrix"])
        if baseline is None:
            baseline = scope
        if baseline != scope or scope[-1] != digest(jobs):
            raise ValueError("unmatched snapshots")
        for key in pins:
            before = evidence["before"][key]
            after = evidence["after"][key]
            if (
                before["spec"] != after["spec"]
                or before["version"] != pins[key]
                or after["version"] != pins[key]
            ):
                raise ValueError("version drift")
        for path, entry in evidence["timings"].items():
            i = entry["index"]
            offset = int(path.split("-")[-1])
            job = jobs[i]
            if entry["job"] != job or job["split"] != split or (i, offset) in calls:
                raise ValueError("assignment")
            record = json.loads((OUT / (path + ".json")).read_bytes())
            agent, question = inputs(i, job)[offset]
            if (
                digest(record) != entry["response"]
                or record["name"] != agent
                or digest(record["question"]) != question
                or record["version"] != pins[agent]
                or record["query"] != entry["query"]
                or record["role"] != "OILGAS_DEV_VALIDATOR"
            ):
                raise ValueError("receipt")
            obj = record["answer"]
            used = tools(obj)
            children = [
                x["tool_result"]["content"][0]
                .get("json", {})
                .get("subagent_name", "")
                .split(".")[-1]
                for x in obj["content"]
                if x["type"] == "tool_result"
                and x["tool_result"]["type"] == "agent_router"
            ]
            proof = None
            if children:
                try:
                    proof = route_proof(t, record, evidence["events"], pins)
                except (ValueError, PermissionError, KeyError):
                    # A missing table, multi-route or unmatched span has no full proof.
                    pass
            observation = dict(
                index=i,
                case=job["case"],
                experiment=job["experiment"],
                topology=job["topology"],
                model=entry["model"],
                endpoint=agent,
                query=entry["query"],
                seconds=record["elapsed"],
                transport=obj.get("status"),
                children=children,
                tools=used,
                child_proof=proof,
                resolver=any("resolve_approved_term" in name for name in used),
                search=any(
                    name.endswith(("_knowledge", "_operations", "_completions"))
                    for name in used
                ),
                route_matches=len(children) == 1
                and children[0]
                in {
                    job["experiment"] + "_" + route + "_AGENT"
                    for route in cases[job["case"]]["routes"]
                },
            )
            calls[i, offset] = observation
            if job["topology"] == "router":
                stats[job["experiment"]].append(observation)
                matched[job["case"], job["experiment"]] = observation
    if set(calls) != {
        (i, k) for i, j in enumerate(jobs) for k, _ in enumerate(inputs(i, j))
    }:
        raise ValueError("missing observation")
    comparisons = {}
    for a, b in (("E2", "E1"), ("E3", "E1"), ("E4", "E2"), ("E5", "E4"), ("E6", "E5")):
        pairs = [
            (x, matched[key, b])
            for (key, arm), x in matched.items()
            if arm == a and (key, b) in matched
        ]
        comparisons[a + "-" + b] = dict(
            n=len(pairs),
            median_latency_delta=round(
                median(x["seconds"] - y["seconds"] for x, y in pairs), 3
            ),
            **{
                k: sum(int(x[k]) - int(y[k]) for x, y in pairs)
                for k in ("resolver", "search", "route_matches")
            },
        )
    totals = dict(
        assignments=len(jobs),
        attempts=len(calls),
        responses=dict(Counter(x["transport"] for x in calls.values())),
        observed_models=dict(Counter(x["model"] for x in calls.values())),
        matrix=digest(jobs),
        router_jobs=sum(map(len, stats.values())),
        verified_routes=sum(bool(x["child_proof"]) for x in calls.values()),
        deltas=comparisons,
    )
    return dict(metrics=totals, calls=list(calls.values()))
