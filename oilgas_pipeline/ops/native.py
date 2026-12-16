"""Isolated SQL and native dbt lab against the runner-built DEV Gold snapshot."""

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import yaml
from ai.ci.semantic import views
from ops.lab import comparison_views
from ai.release.snapshot import sha, digest
from ops.session import OUT, HERE, sf, safe_message


def project(t):
    if t.env != "DEV":
        raise PermissionError("DEV comparison")
    scope = {
        "type": "snowflake",
        "user": "session",
        "account": "session",
        "database": t.db,
        "schema": "DBT_" + t.release,
        "warehouse": "OILGAS_DEV_QUERY_WH",
        "role": "OILGAS_DEV_CI",
        "threads": 2,
    }
    files = {
        "profiles.yml": yaml.safe_dump(
            {"checklab": {"target": "dev", "outputs": {"dev": scope}}}
        ),
        "dbt_project.yml": yaml.safe_dump(
            {
                "name": "checklab",
                "version": "1.0.0",
                "profile": "checklab",
                "config-version": 2,
            }
        ),
        "macros/semantic_view.sql": (
            HERE / "dbt/macros/materializations/semantic_view.sql"
        ).read_text(),
    }
    resources = views(t)
    for key in comparison_views(t):
        v = resources[key]
        name = v["name"].split(".")[-1]
        # Freeze the evaluated refs to the same release Gold as the SQL probe.
        definition = v["ddl"].removeprefix("create semantic view " + v["name"] + " ")
        files["models/" + name.lower() + ".sql"] = (
            "{{ config(materialized='semantic_view') }}\n"
            + definition.replace(v["name"], "{{ this }}")
        )
    return files


def run(r, t, op, budget):
    if not op.isidentifier() or r.role != "OILGAS_DEV_CI":
        raise PermissionError("lab")
    files = project(t)
    schema = t.db + ".DBT_" + t.release
    stage = "@" + schema + ".ARTIFACTS/" + op + "/"
    obj = schema + ".NATIVE_" + op.upper()
    if r.rows("list " + stage):
        raise ValueError("non-empty native inputs")
    with TemporaryDirectory() as tmp:
        for rel, content in files.items():
            p = Path(tmp) / rel
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(content.encode())
            path = stage + ("" if "/" not in rel else rel.split("/")[0] + "/")
            r.sql(
                f"put '{p.as_uri()}' {path} auto_compress=false overwrite=false"
            ).fetchall()
            dest = Path(tmp) / "readback"
            dest.mkdir(exist_ok=True)
            r.sql(f"get {stage}{rel} '{dest.as_uri()}/'").fetchall()
            if sha(dest / p.name) != sha(p):
                raise ValueError("native inputs differ")
    budget.reserve(op, "serverless", 90)
    completed = False
    try:
        r.sql(f"create dbt project {obj} from '{stage}' default_target='dev'")
        print("native project", r.cur.sfqid, flush=True)
        res = r.sql(f"execute dbt project {obj} args='build --target dev'").fetchall()
        completed = True
        print("native build", r.cur.sfqid, digest(res), flush=True)
    except sf.Error as e:
        print("native", safe_message(e), r.cur.sfqid)
    out = {}
    resources = views(t)
    for key in comparison_views(t):
        v = resources[key]
        schema = t.db + ".SQL_" + t.release + "."
        name = v["name"].split(".")[-1]
        if not r.rows(
            "show semantic views like '" + name + "' in schema " + schema[:-1]
        ):
            r.sql(v["ddl"].replace(v["name"], schema + name))
    from ai.ci.full import verified_queries

    scope = comparison_views(t)
    for key, query in verified_queries(t).items():
        if key.split("_")[0] not in scope:
            continue
        result = {}
        for prefix in ("AI", "SQL", "DBT"):
            try:
                sql = query.replace(
                    t.ai + ".", t.db + "." + prefix + "_" + t.release + "."
                )
                rows = r.sql("select * from (" + sql + ") order by all").fetchall()
                result[prefix] = dict(
                    query=r.cur.sfqid, count=len(rows), checksum=digest(rows)
                )
            except sf.Error as e:
                print(key, prefix, safe_message(e))
        out[key] = result
        print(key, list(result), len({s["checksum"] for s in result.values()}))
    with (OUT / (op + ".json")).open("x") as f:
        json.dump(out, f)
    if (
        not completed
        or not out
        or any(
            set(routes) != {"AI", "SQL", "DBT"}
            or len({x["checksum"] for x in routes.values()}) != 1
            or not all(x["count"] for x in routes.values())
            for routes in out.values()
        )
    ):
        raise ValueError("native deployment parity incomplete")
