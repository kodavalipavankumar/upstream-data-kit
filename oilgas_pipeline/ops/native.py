"""Isolated two-view SQL and native dbt lab against the runner-built DEV Gold snapshot."""

from pathlib import Path
from tempfile import TemporaryDirectory
import re
import json
import yaml
from ai.ci.semantic import views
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
    for key in ("SV01", "SV06"):
        v = views(t)[key]
        name = v["name"].split(".")[-1]
        # Freeze the evaluated refs to the same R0001 Gold as the SQL probe.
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
    stage = "@" + t.db + ".OPS.WORK_" + t.release + "/" + op + "/"
    obj = t.ai + ".NATIVE_" + op.upper()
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
    try:
        r.sql(f"create dbt project {obj} from '{stage}' default_target='dev'")
        print("native project", r.cur.sfqid, flush=True)
        res = r.sql(f"execute dbt project {obj} args='build --target dev'").fetchall()
        print("native build", r.cur.sfqid, digest(res), flush=True)
    except sf.Error as e:
        print("native", safe_message(e), r.cur.sfqid)
    out = {}
    for key in ("SV01", "SV06"):
        v = views(t)[key]
        schema = t.db + ".SQL_" + t.release + "."
        name = v["name"].split(".")[-1]
        if not r.rows(
            "show semantic views like '" + name + "' in schema " + schema[:-1]
        ):
            r.sql(v["ddl"].replace(v["name"], schema + name))
        query = re.search(r"SQL '(SELECT [^']+)'", v["ddl"])[1]
        result = {}
        for prefix in ("AI", "SQL", "DBT"):
            try:
                rows = r.sql(
                    query.replace(
                        v["name"], t.db + "." + prefix + "_" + t.release + "." + name
                    )
                    + " order by all"
                ).fetchall()
                result[prefix] = dict(
                    query=r.cur.sfqid, count=len(rows), checksum=digest(rows)
                )
            except sf.Error as e:
                print(key, prefix, safe_message(e))
        out[key] = result
        print(key, list(result), len({s["checksum"] for s in result.values()}))
    (OUT / (op + ".json")).write_text(json.dumps(out))
