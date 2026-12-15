"""Versioned, isolated DEV experiment endpoints from the frozen assignment matrix."""

import json
import yaml

from ai.ci.render import render
from ai.evals.runtime import catalog, matrix, validate_matrix
from ai.release.snapshot import digest
from ops.session import OUT

BASE = "claude-haiku-4-5"
ALTERNATIVE = "claude-opus-5-5"


def assignments():
    full = list(matrix())
    validate_matrix(full)
    ids = {
        x["case"] for x in full if x["topology"] != "router" or x["experiment"] != "E5"
    }
    jobs = [j for j in full if j["case"] in ids]
    existing = [
        json.loads(row)
        for row in (OUT.parent / "optimized-dev-comparisons.jsonl")
        .read_bytes()
        .splitlines()
    ]
    if len(existing) != 104 or sorted(map(digest, existing)) != sorted(
        map(digest, jobs)
    ):
        raise ValueError("matrix drift")
    return existing


def endpoint(job):
    if job["model_slot"] == "alternative":
        return "ALT_VOLVE_AGENT"
    kind = job["topology"]
    base = {
        "router": "MASTER_ORCHESTRATOR",
        "flat": "OILGAS_FLAT",
        "toolset": "TOOLSET_AGENT",
    }
    if kind == "direct":
        name = catalog()[0][job["case"]]["routes"][0] + "_AGENT"
    else:
        name = base[kind]
    return job["experiment"] + "_" + name


def variants(t, arm, model=BASE):
    if t.env != "DEV" or arm not in ("E1", "E2", "E3", "E4", "E5", "E6", "ALT"):
        raise PermissionError("isolated DEV arms")
    files = render(
        t,
        experiment="E5" if arm == "ALT" else arm,
        model=ALTERNATIVE if arm == "ALT" else model,
    )
    raw = {
        p.split("/")[1].upper(): yaml.safe_load(spec)
        for p, spec in files.items()
        if p.endswith("agent_spec.yaml")
    }
    prefix = t.ai + "."
    result = {}
    for name, obj in raw.items():
        if arm == "ALT" and name != "VOLVE_AGENT":
            continue
        if name in ("OILGAS_FLAT", "TOOLSET_AGENT") and arm != "E5":
            continue

        def remap(value):
            if not value.startswith(prefix) or value[len(prefix) :] not in raw:
                raise ValueError("unbound lab agent")
            return prefix + arm + "_" + value[len(prefix) :]

        for resource in obj["tool_resources"].values():
            for child in resource.get("subagents", []):
                child["name"] = remap(child["name"])
            if "agent_name" in resource:
                resource["agent_name"] = remap(resource["agent_name"])
        result[arm + "_" + name] = yaml.safe_dump(
            obj, sort_keys=False, allow_unicode=True
        )
    return result


def install(run, t, arm, attempt):
    from ops.trial_agents import deploy

    existing = {x["name"] for x in run.rows("show agents in schema " + t.ai)}
    versions = {}
    for name, spec in variants(t, arm).items():
        if name in existing:
            rows = run.rows("show versions in agent " + t.ai + "." + name)
            (current,) = [r for r in rows if str(r["is_default"]).lower() == "true"]
            if current["name"] in ("LIVE", "VERSION$1") or yaml.safe_load(
                current["agent_spec"]
            ) != yaml.safe_load(spec):
                raise PermissionError("different existing endpoint " + name)
            versions[name] = current["name"]
            continue
        receipt = deploy(run, t, {name: spec}, attempt + "_" + name.lower())
        versions[name] = receipt[name]["version"]
    path = OUT / (attempt + "-" + arm + ".json")
    with path.open("x") as f:
        json.dump(versions, f)
    return versions


def tasks(job):
    from ai.orchestration.explicit import plan

    question = catalog()[0][job["case"]]["question"]
    if job["topology"] != "explicit":
        return [(endpoint(job), question)]
    requests = plan(question)
    if job["case"] == "OG043":
        requests["KNOWLEDGE_AGENT"] = (
            "General engineering context only. Do not infer a cause"
        )
    return [
        (job["experiment"] + "_" + name, task + ". " + question)
        for name, task in requests.items()
    ]


def collect(a, t, b, versions, op, indices, seconds=590):
    """Observe real DEV calls on separate sessions. Never infer correctness from HTTP or SQL success."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    import os
    import time
    from threading import Event
    from ops.campaign import objects, grants, serving, defaults
    from ops.runtime import principal
    from ops.session import Run, sf, safe_message
    from ops.trial_agents import ask
    from ops.limits import warehouse
    from ops.traces import monitor_sql, read_child

    jobs = assignments()
    if t.env != "DEV" or not op.isidentifier() or len(indices) != len(set(indices)):
        raise ValueError("scope")
    work = []
    for index in indices:
        job = jobs[index]
        if job["role"] != "consumer" or job["prior"]:
            raise PermissionError("wrong persona")
        children = tasks(job)
        if not children:
            raise ValueError("no route")
        for offset, (name, question) in enumerate(children):
            if name not in versions:
                raise ValueError(name)
            work.append((index, offset, name, question))
    stop = Event()
    evidence = {
        "versions": versions,
        "matrix": digest(jobs),
        "timings": {},
        "events": {},
        "threads": {},
    }
    root = OUT / (op + "-evidence.json")
    if root.exists():
        raise FileExistsError(op)
    with (
        grants(a, t, objects(t, versions)) as rights,
        principal(a, "DEV_CI") as (owner, _),
        principal(a, "DEV_VALIDATOR") as (v, key),
        ExitStack() as sessions,
    ):
        evidence["rights"] = rights
        evidence["before"] = defaults(v, t, versions)
        runs = [v]
        for i in range(3):
            con = sf.connect(
                account=os.environ["SNOWFLAKE_ACCOUNT"],
                user=v.role + "_SVC",
                role=v.role,
                private_key=key,
                warehouse="OILGAS_DEV_QUERY_WH",
                enable_server_session_keep_alive_auto_detection=False,
                login_timeout=20,
                network_timeout=120,
                session_parameters={
                    "QUERY_TAG": "OILGAS_DEV_MATCHED",
                    "STATEMENT_TIMEOUT_IN_SECONDS": 90,
                    "STATEMENT_QUEUED_TIMEOUT_IN_SECONDS": 10,
                },
            )
            sessions.callback(con.close)
            r = Run(con)
            r.role = v.role
            r.sql("use secondary roles none")
            if r.sql("select current_role(),current_user()").fetchone() != (
                r.role,
                r.role + "_SVC",
            ):
                raise PermissionError("wrong identity")
            runs.append(r)
        with serving(owner, t, b, op), warehouse(a, b, op, "DEV_AUTHOR", seconds):
            for r in runs:
                r.deadline = a.deadline

            def perform(r, task):
                index, offset, name, question = task
                operation = f"{op}-{index:03}-{offset}"
                if stop.is_set() or r.deadline - time.monotonic() <= 100:
                    return
                try:
                    response = ask(
                        r,
                        t,
                        b,
                        operation,
                        name,
                        versions[name],
                        question,
                        cap=500 if ("MASTER" in name or "FLAT" in name) else 350,
                    )
                    ans = response["answer"]
                    if ans.get("status") != "completed":
                        if "limit" in str(ans.get("message", "")).lower():
                            stop.set()
                    evidence["timings"][operation] = dict(
                        index=index,
                        job=jobs[index],
                        model=ans.get("metadata", {}).get("orchestration_model"),
                        query=response["query"],
                        elapsed=response["elapsed"],
                        response=digest(response),
                    )
                    if jobs[index]["topology"] == "router":
                        evidence["threads"][operation] = []
                        for block in ans.get("content", []):
                            tr = block.get("tool_result", {})
                            if (
                                tr.get("type") != "agent_router"
                                or tr.get("status") != "success"
                            ):
                                continue
                            try:
                                (payload,) = [
                                    z["json"]
                                    for z in tr["content"]
                                    if z["type"] == "json"
                                ]
                                evidence["threads"][operation].append(
                                    read_child(r, payload)
                                )
                            except (sf.Error, KeyError, TypeError, ValueError) as e:
                                evidence["timings"][operation]["thread_error"] = type(
                                    e
                                ).__name__
                except sf.Error as e:
                    evidence["timings"][operation] = dict(
                        index=index, job=jobs[index], error=e.errno, query=e.sfqid
                    )
                    print(operation, safe_message(e), flush=True)
                    if "limit" in str(e).lower() or e.errno in (608, 390100):
                        stop.set()

            with ThreadPoolExecutor(max_workers=len(runs)) as pool:
                for pos in range(0, len(work), len(runs)):
                    if stop.is_set() or a.deadline - time.monotonic() <= 100:
                        break
                    list(pool.map(perform, runs, work[pos : pos + len(runs)]))
                    if len(evidence["timings"]) >= 4 and all(
                        "error" in row
                        for row in list(evidence["timings"].values())[-4:]
                    ):
                        break
            for name in versions:
                if a.deadline - time.monotonic() < 10:
                    break
                try:
                    rows = v.rows(monitor_sql(t, name))
                    evidence["events"][name] = dict(rows=rows, query=v.cur.sfqid)
                except sf.Error as e:
                    print(name, safe_message(e))
            if a.deadline - time.monotonic() > 10:
                rows = v.rows(f"""select query_id,role_name,warehouse_name,execution_status,rows_produced,sha2(query_text,256) sql_sha
                 from table({t.db}.information_schema.query_history_by_user(result_limit=>5000))
                 where role_name='OILGAS_DEV_VALIDATOR' and start_time>=dateadd(hour,-2,current_timestamp())""")
                evidence["events"]["history"] = dict(query=v.cur.sfqid, rows=rows)
        v.deadline = None
        evidence["after"] = defaults(v, t, versions)
        with root.open("x") as file:
            json.dump(evidence, file, default=str)
    return evidence
