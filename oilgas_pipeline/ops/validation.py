"""Queries for the independent release validator and the negative persona runs."""

import re
from ai.ci.semantic import views
from ai.ci.render import read
from ai.release.snapshot import digest
from ai.knowledge.catalog import Resolver
from ops.session import sf


def access(run, t, *, allowed, denied):
    """Exercise actual object reads. An unrelated SQL, network or billing failure is inconclusive."""
    run.sql("use secondary roles none")
    if run.sql("select current_user(),current_role()").fetchone() != (
        run.role + "_SVC",
        run.role,
    ):
        raise PermissionError("service identity")
    if run.role not in {
        "OILGAS_PROD_CONSUMER",
        "OILGAS_STRUCTURED_ONLY",
        "OILGAS_DOCS_ONLY",
        "OILGAS_DEV_VALIDATOR",
        "OILGAS_VALIDATOR",
        "OILGAS_DEV_CI",
        "OILGAS_PROD_DEPLOY",
    }:
        raise PermissionError("persona")
    if run.role.startswith("OILGAS_DEV_") != (t.env == "DEV"):
        raise PermissionError("foreign persona")
    other = "OILGAS_GOLD_" + ("PROD" if t.env == "DEV" else "DEV")
    tests = {
        "foreign": f"use database {other}",
        "structured": f"select count(*) from {t.schema('MART')}.FCT_PRODUCTION_MONTHLY",
        "document": f"list @{t.ai}.ORIGINALS/",
        "resolver": f"call {t.ai}.RESOLVE_APPROVED_TERM('water cut','production')",
        "control": "select count(*) from OILGAS_OPS.CONTROL_PLANE.SEALED_RELEASE_MANIFEST",
        "route": "select release_id,digest,endpoint from OILGAS_OPS.CONTROL_PLANE.CONSUMER_ROUTE",
        "analyst": next(iter(example_queries(t).values())),
        "search": f"""select snowflake.cortex.search_preview('{t.ai}.KNOWLEDGE_DOC_SEARCH',
              '{{"query":"vertical depth","columns":["DOC_ID"],"limit":1}}')""",
    }
    if not denied or "foreign" not in denied or set(denied) & set(allowed):
        raise ValueError("persona matrix")
    result = {}
    for key in [*allowed, *denied]:
        try:
            rows = run.sql(tests[key]).fetchall()
        except sf.Error as e:
            if key not in denied or e.errno not in {2003, 2043, 3001} or not e.sfqid:
                raise
            result[key] = {"denied": True, "query": e.sfqid, "code": e.errno}
        else:
            if key in denied or not rows:
                raise PermissionError(key)
            result[key] = {
                "denied": False,
                "query": run.cur.sfqid,
                "rows": digest(rows),
            }
    return result


def example_queries(t):
    out = {}
    for key, v in views(t).items():
        sql = re.search(r"SQL '(SELECT [^']+)'", v["ddl"])
        if not sql or t.ai not in sql[1] or ";" in sql[1]:
            raise ValueError("missing semantic example " + key)
        out[key] = sql[1]
    return out


def context_input(packet, argument):
    """Observe the actual downstream tool request. An enabled resolver alone proves nothing."""
    if not isinstance(argument, str) or not packet.get("bindings"):
        return False
    from ai.release.snapshot import canonical

    if canonical(packet).decode() in argument:
        return True
    for binding in packet["bindings"]:
        for field in ("term_id", "field", "grain", "units", "revision"):
            value = str(binding[field]).strip()
            pattern = r"(?<!\w)" + re.escape(value) + r"(?!\w)"
            if field == "revision":
                pattern = r"\brevision[\s:=]+" + pattern
            if not value or not re.search(pattern, argument, re.I):
                return False
        if binding["view"].casefold() not in argument.casefold():
            return False
    return True


def bindings(run, t):
    resolver = Resolver(t)
    if not resolver.terms:
        raise ValueError("no authorized terms for this environment")
    rows = run.sql(
        "select term_id,logical_resource_id,field,grain,units,revision from "
        + t.schema("KNOWLEDGE")
        + ".GLOSSARY order by term_id"
    ).fetchall()
    expected = sorted(
        tuple(
            str(term[k])
            for k in (
                "term_id",
                "logical_resource_id",
                "field",
                "grain",
                "units",
                "revision",
            )
        )
        for term in resolver.terms.values()
    )
    if [tuple(map(str, row)) for row in rows] != expected:
        raise ValueError("term or metric drift")
    return {"query": run.cur.sfqid, "hash": digest(expected)}


def search_probe(run, t, service, corpus):
    cfg = next(
        s
        for s in read("search/service_registry.yaml").values()
        if service == t.ai + "." + s[0]
    )
    scope = next(k for k, v in read("search/service_registry.yaml").items() if v == cfg)
    expected = {
        (r["doc"], r["revision"], r["content_hash"])
        for r in corpus
        if r["scope"] == scope
    }
    if not expected:
        raise ValueError("empty service")
    rows = run.sql(
        f"select distinct doc_id,revision_id,content_hash from {t.schema('KNOWLEDGE')}.{cfg[1]}"
    ).fetchall()
    if set(rows) != expected:
        raise ValueError("membership")
    import json

    for doc, revision, h in sorted(expected):
        body = dict(
            query=doc,
            columns=[
                "DOC_ID",
                "REVISION_ID",
                "CONTENT_HASH",
                "CHUNK_ID",
                "CITATION_TITLE",
            ],
            filter={"@eq": {"DOC_ID": doc}},
            limit=1,
        )
        raw = run.sql(
            "select snowflake.cortex.search_preview(%s,%s)",
            params=(service, json.dumps(body)),
        ).fetchone()[0]
        data = json.loads(raw) if isinstance(raw, str) else raw
        (hit,) = data["results"]
        if (hit["DOC_ID"], hit["REVISION_ID"], hit["CONTENT_HASH"]) != (
            doc,
            revision,
            h,
        ) or not hit["CITATION_TITLE"].endswith(
            "sha256=" + h + " | chunk=" + hit["CHUNK_ID"]
        ):
            raise ValueError("index mismatch")
    return True


def readback_sql(t):
    """Only fixed reference and metadata statements. Render separately from execution."""
    from ai.evals.runtime import reference_sql

    for name, (_, sql) in reference_sql(t).items():
        yield "truth_" + name, sql
    for name, sql in example_queries(t).items():
        yield name, sql
    for name in [*read("agents/registry.yaml"), "MASTER_ORCHESTRATOR"]:
        if name == "DATA_STEWARD_AGENT" and t.env == "PROD":
            continue
        yield "version_" + name, "show versions in agent " + t.ai + "." + name
    for service, _, _ in read("search/service_registry.yaml").values():
        yield (
            "search_" + service,
            "describe cortex search service " + t.ai + "." + service,
        )
    yield "originals", "list @" + t.ai + ".ORIGINALS/"
    yield (
        "bindings",
        "select term_id,revision,logical_resource_id,field,grain,units from "
        + t.schema("KNOWLEDGE")
        + ".GLOSSARY order by term_id",
    )


if __name__ == "__main__":
    import argparse
    from ai.ci.semantic import Target

    parser = argparse.ArgumentParser()
    parser.add_argument("env", choices=("DEV", "PROD"))
    parser.add_argument("release")
    args = parser.parse_args()
    for key, stmt in readback_sql(Target(args.env, args.release)):
        print("-- " + key)
        print(stmt.rstrip(";") + ";")
