"""Manual dispatch on one isolated DEV lab branch with a per-run OIDC identity."""

import os
import re
import tempfile
import time
import json
import subprocess
from pathlib import Path
from urllib.parse import urlparse
import requests
import yaml
from ai.ci.semantic import Target, views
from ai.release.snapshot import digest
from ops.native import project
from ops.lab import install, comparison_views
from ops.session import sf
from ops.allowance import lease

ROLE = "OILGAS_DEV_COMPARE"
WH = "OILGAS_DEV_QUERY_WH"


def token():
    e = os.environ
    if (
        e["GITHUB_EVENT_NAME"] != "workflow_dispatch"
        or e["GITHUB_REF"] != "refs/heads/lab-compare"
        or e["GITHUB_SHA"] != e["EXPECTED_SHA"]
    ):
        raise PermissionError("context")
    url = e["ACTIONS_ID_TOKEN_REQUEST_URL"]
    host = urlparse(url)
    if host.scheme != "https" or not (host.hostname or "").endswith(
        ".actions.githubusercontent.com"
    ):
        raise PermissionError("issuer")
    res = requests.get(
        url,
        params={"audience": "oilgas-compare-" + e["GITHUB_REPOSITORY_ID"]},
        headers={"Authorization": "Bearer " + e["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]},
        timeout=10,
        allow_redirects=False,
    )
    if res.status_code != 200:
        raise PermissionError("identity")
    from ai.ci.identity import verify

    return verify(
        res.json()["value"],
        dict(e, OILGAS_AUDIENCE="oilgas-compare-" + e["GITHUB_REPOSITORY_ID"]),
        "compare",
    )


def main():
    from ai.knowledge.authorization import future
    from ai.release.package import package

    t = Target("DEV", os.environ["RELEASE_ID"])
    future(t)
    reviewed = json.loads(os.environ["OILGAS_REVIEW_JSON"])["statement"]
    _, manifest = package(
        t,
        reviewed["source"],
        reviewed["as_of"],
        commit=os.environ["GITHUB_SHA"],
        corpus=reviewed["corpus"],
        thin=False,
    )
    with lease(
        "compare-" + t.release, "compare", binding=os.environ["GITHUB_SHA"]
    ) as hold:
        _compare(t, hold, manifest)


def _compare(t, hold, manifest):
    hold.check()
    account = os.environ["SNOWFLAKE_ACCOUNT"]
    docs = project(t)
    args = dict(
        account=account,
        role=ROLE,
        user=ROLE + "_SVC",
        warehouse=WH,
        authenticator="WORKLOAD_IDENTITY",
        workload_identity_provider="OIDC",
        token=token(),
        enable_server_session_keep_alive_auto_detection=False,
        session_parameters={
            "QUERY_TAG": "OILGAS_ACTIONS_COMPARE_" + t.release + "_" + hold.id,
            "STATEMENT_TIMEOUT_IN_SECONDS": 60,
        },
    )
    hold.check()
    with sf.connect(**args) as db:
        c = db.cursor()
        c.execute("use secondary roles none")
        if c.execute("select current_role(),current_user()").fetchone() != (
            ROLE,
            ROLE + "_SVC",
        ):
            raise PermissionError("role")
        print("WIF OK", c.sfqid, flush=True)
        try:
            c.execute("use database OILGAS_GOLD_PROD")
        except sf.Error as exc:
            if exc.errno != 2043:
                raise
            print("PROD denied", c.sfqid)
        else:
            raise PermissionError("unexpected access")
        for _ in range(12):
            hold.check()
            if (
                c.execute("show warehouses like 'OILGAS_DEV_QUERY_WH'").fetchone()[1]
                == "STARTED"
            ):
                break
            time.sleep(3)
        else:
            raise TimeoutError("comparison warehouse not open")
        sqlschema = t.db + ".SQLJOB_" + t.release
        scope = comparison_views(t)
        resources = views(t)
        definitions = [resources[key] for key in scope]
        for v in definitions:
            hold.check()
            name = v["name"].split(".")[-1]
            if not c.execute(
                f"show semantic views like '{name}' in schema {sqlschema}"
            ).fetchall():
                c.execute(v["ddl"].replace(t.ai + ".", sqlschema + "."))
                print("SQL", name, c.sfqid, flush=True)
        with tempfile.TemporaryDirectory() as d:
            profile = yaml.safe_load(docs["profiles.yml"])
            dev = profile["checklab"]["outputs"]["dev"]
            dev.update(
                account="{{ env_var('DBT_ENV_SECRET_SERVER') }}",
                role=ROLE,
                user=ROLE + "_SVC",
                schema="DBTJOB_" + t.release,
                authenticator="workload_identity",
                workload_identity_provider="OIDC",
                token="{{ env_var('DBT_ENV_SECRET_JOB') }}",
            )
            docs["profiles.yml"] = yaml.safe_dump(profile)
            for rel, data in docs.items():
                path = Path(d) / rel
                path.parent.mkdir(exist_ok=True)
                path.write_text(data, encoding="utf8")
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("ACTIONS_", "GITHUB_", "SNOWFLAKE_", "OILGAS_"))
            }
            hold.check()
            env.update(
                DBT_ENV_SECRET_SERVER=account,
                DBT_ENV_SECRET_JOB=token(),
                DBT_SEND_ANONYMOUS_USAGE_STATS="false",
            )
            run = subprocess.run(
                ["dbt", "build", "--target", "dev", "--profiles-dir", d],
                cwd=d,
                env=env,
                timeout=min(150, hold.remaining()),
                capture_output=True,
            )
            if run.returncode:
                safe = re.findall(
                    r"(?:[0-9]{6} \([0-9A-Z]{5}\)|(?:Compilation|Database|Runtime|Parsing) Error|[A-Za-z]+Error:)",
                    run.stdout.decode("utf8", "replace"),
                )
                print("dbt stopped", safe[-6:])
                raise SystemExit(1)
            results = json.loads((Path(d) / "target/run_results.json").read_text())[
                "results"
            ]
            if len(results) != len(definitions) or any(
                x["status"] != "success" for x in results
            ):
                raise ValueError("dbt incomplete")
            print("dbt models", len(results))
        from ai.ci.full import verified_queries

        for key, sql in verified_queries(t).items():
            if key.split("_")[0] not in scope:
                continue
            hashes = []
            for path in ("SQLJOB", "DBTJOB"):
                hold.check()
                query = sql.replace(
                    t.ai + ".", t.db + "." + path + "_" + t.release + "."
                )
                rows = c.execute(
                    "select * from (" + query + ") order by all"
                ).fetchall()
                hashes.append(digest(rows))
                print(key, path, len(rows), hashes[-1], c.sfqid)
            if not rows or len(set(hashes)) != 1:
                raise ValueError("different outputs")
        for path in ("SQLJOB", "DBTJOB"):
            hold.check()
            install(c, t, path, manifest=manifest, hold=hold)


if __name__ == "__main__":
    main()
