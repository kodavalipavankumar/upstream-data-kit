"""Candidate evaluation windows. Scoped grants are removed before the run returns."""

from contextlib import contextmanager, ExitStack
import json
import re
import time

from ai.ci.semantic import views
from ai.evals.runtime import catalog
from ai.release.snapshot import digest
from ops.runtime import principal
from ops.session import OUT, sf, safe_message
from ops.limits import warehouse
from ops.trial_agents import ask

SEARCH = ("COMPLETIONS_DOC_SEARCH", "KNOWLEDGE_DOC_SEARCH", "OPERATIONS_DOC_SEARCH")
TOOLS = (
    "DOCUMENT_LINK(VARCHAR)",
    "GET_HFTS_JOB_STAGE_METRIC(VARCHAR, VARCHAR)",
    "GET_REPORT_EVIDENCE_V2(VARCHAR)",
    "RESOLVE_APPROVED_TERM(VARCHAR, VARCHAR)",
    "RESOLVE_WELL_ID(VARCHAR, VARCHAR)",
    "WELL_360(VARCHAR)",
)
FUNCTIONS = (
    "CALCULATE_WATER_CUT(FLOAT, FLOAT)",
    "UNIT_CONVERT(FLOAT, VARCHAR, VARCHAR)",
)


def objects(t, versions):
    for info in views(t).values():
        yield "SELECT", "SEMANTIC VIEW", info["name"]
    for name in versions:
        if not re.fullmatch("[A-Z0-9_]+", name):
            raise ValueError("agent")
        yield "USAGE", "AGENT", t.ai + "." + name
        yield "MONITOR", "AGENT", t.ai + "." + name
    for k, group in (
        ("CORTEX SEARCH SERVICE", SEARCH),
        ("FUNCTION", FUNCTIONS),
        ("PROCEDURE", TOOLS),
    ):
        for name in group:
            yield "USAGE", k, t.ai + "." + name
    # Analyst can generate SQL against the physical relations underlying each view.
    tables = {dep for view in views(t).values() for dep in view["depends"]}
    tables.update(
        t.schema("MART") + "." + n
        for n in ("DIM_WELL", "AGG_FRAC_JOB_STAGE", "AGG_WELL_DOMAIN_COVERAGE")
    )
    for table in sorted(tables):
        yield "SELECT", "TABLE", table
    for name in ("GLOSSARY", "OPERATIONS_DOC_SOURCE"):
        yield "SELECT", "TABLE", t.schema("KNOWLEDGE") + "." + name
    yield "READ", "STAGE", t.ai + ".ORIGINALS"


@contextmanager
def grants(a, t, permissions):
    if a.role != "ACCOUNTADMIN" or t.release == "R0001":
        raise PermissionError("candidate")
    role = "OILGAS_" + ("DEV_" if t.env == "DEV" else "") + "VALIDATOR"

    def held():
        return {
            (r["privilege"], r["name"], r["granted_on"])
            for r in a.rows("show grants to role " + role)
        }

    baseline = held()
    with ExitStack() as undo:
        for privilege, kind, obj in permissions:
            if (
                privilege not in ("USAGE", "MONITOR", "READ", "SELECT")
                or kind
                not in (
                    "CORTEX SEARCH SERVICE",
                    "FUNCTION",
                    "PROCEDURE",
                    "SEMANTIC VIEW",
                    "AGENT",
                    "TABLE",
                    "VIEW",
                    "STAGE",
                    "SCHEMA",
                )
                or kind == "VIEW"
                and (
                    privilege != "SELECT"
                    or obj != t.schema("KNOWLEDGE") + ".APPROVED_DOCUMENT_REVISIONS"
                )
                or not re.fullmatch(r"[A-Z0-9_.(), ]+", obj)
                or not any(
                    obj == t.schema(n) or obj.startswith(t.schema(n) + ".")
                    for n in ("MART", "AI", "KNOWLEDGE")
                )
            ):
                raise PermissionError("candidate scope")
            if any(p == privilege and name == obj for p, name, _ in baseline):
                continue
            clause = f"{privilege} on {kind} {obj}"
            a.sql(f"grant {clause} to role {role}")
            undo.callback(a.sql, f"revoke {clause} from role {role}")
        yield digest(sorted(held()))
    if held() != baseline:
        raise PermissionError("grants changed")


@contextmanager
def search_owner(a, t):
    """Keep the validator separate from the owner of the search services."""
    if t.env == "DEV":
        with principal(a, "DEV_CI") as (owner, _):
            yield owner
    elif t.env == "PROD" and t.release != "R0001":
        from ops.session import session

        with session() as owner:
            owner.switch("RELEASE_OWNER")
            yield owner
    else:
        raise PermissionError("environment")


@contextmanager
def serving(owner, t, budget, op):
    if owner.role != ("OILGAS_RELEASE_OWNER" if t.env == "PROD" else "OILGAS_DEV_CI"):
        raise PermissionError("service owner")
    states = owner.rows("show cortex search services in schema " + t.ai)
    if {x["name"] for x in states} != set(SEARCH) or any(
        x["indexing_state"] != "SUSPENDED" or x["serving_state"] != "SUSPENDED"
        for x in states
    ):
        raise PermissionError("search baseline")
    budget.reserve(op + "-serving", "index", 30)
    with ExitStack() as stack:
        for name in SEARCH:
            prefix = f"alter cortex search service {t.ai}.{name}"
            owner.sql(prefix + " resume serving")
            stack.callback(owner.sql, prefix + " suspend serving")
        yield


def defaults(v, t, versions):
    proof = {}
    for name, version in versions.items():
        rows = v.rows("show versions in agent " + t.ai + "." + name)
        (row,) = [x for x in rows if str(x["is_default"]).lower() == "true"]
        if version != row["name"] or not re.fullmatch(
            r"VERSION\$(?:[2-9]|[1-9]\d+)", version
        ):
            raise PermissionError("default version drift")
        proof[name] = {
            "version": version,
            "query": v.cur.sfqid,
            "spec": digest(row["agent_spec"]),
        }
    return proof


def run_batch(a, b, t, versions, op, jobs, seconds=570):
    if not re.fullmatch("[a-z0-9_-]{1,32}", op):
        raise ValueError("batch")
    cases = catalog()[0]
    prod = t.env == "PROD"
    with (
        grants(a, t, objects(t, versions)) as rights,
        search_owner(a, t) as owner,
        principal(a, "VALIDATOR" if prod else "DEV_VALIDATOR") as (v, _),
    ):
        record = {"grants": rights, "before": defaults(v, t, versions), "attempts": []}
        with (
            serving(owner, t, b, op),
            warehouse(a, b, op, "RELEASE_OWNER" if prod else "DEV_AUTHOR", seconds),
        ):
            v.deadline = a.deadline
            for idx, (case, name) in enumerate(jobs):
                if v.deadline - time.monotonic() < 90:
                    break
                if cases[case]["role"] != "consumer" or cases[case].get("prior"):
                    raise PermissionError("requires specific principal or thread")
                key = f"{op}-{idx}-{case}"
                try:
                    ask(
                        v,
                        t,
                        b,
                        key,
                        name,
                        versions[name],
                        cases[case]["question"],
                        cap=500 if name.startswith("MASTER") else 350,
                    )
                except sf.Error as e:
                    print(case, safe_message(e), flush=True)
                    record["attempts"].append(
                        dict(case=case, error=e.errno, query=e.sfqid)
                    )
                    if len(record["attempts"]) >= 2 and all(
                        "error" in x for x in record["attempts"][-2:]
                    ):
                        break
                else:
                    record["attempts"].append(
                        dict(case=case, receipt=key, query=v.cur.sfqid)
                    )
            for name in ("MASTER_ORCHESTRATOR", "VOLVE_AGENT"):
                if name not in versions or v.deadline - time.monotonic() < 15:
                    break
                try:
                    rows = v.rows(f"""select timestamp,trace,record:name::string as event,record_type,
                       object_keys(record_attributes) as fields,object_keys(resource_attributes) as meta,
                       record_attributes:"snow.ai.observability.request_id"::string as request_id
                       from table(snowflake.local.get_ai_observability_events(
                         '{t.db}','AI_{t.release}','{name}','CORTEX AGENT'))
                       where timestamp > dateadd(hour,-2,current_timestamp())
                       order by timestamp desc limit 350""")
                    record[name] = dict(query=v.cur.sfqid, events=rows)
                    print("observed", name, len(rows), flush=True)
                except sf.Error as e:
                    print(name, safe_message(e), flush=True)
            v.deadline = None
        record["after"] = defaults(v, t, versions)
        with (OUT / (op + "-batch.json")).open("x") as f:
            json.dump(record, f, default=str)
    return record
