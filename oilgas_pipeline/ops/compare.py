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
from ops.lab import install
from ops.session import sf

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
    return res.json()["value"]


def main():
    t = Target("DEV", os.environ["RELEASE_ID"])
    if t.release == "R0001":
        raise PermissionError("retired")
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
            "QUERY_TAG": "OILGAS_ACTIONS_COMPARE",
            "STATEMENT_TIMEOUT_IN_SECONDS": 60,
        },
    )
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
            if (
                c.execute("show warehouses like 'OILGAS_DEV_QUERY_WH'").fetchone()[1]
                == "STARTED"
            ):
                break
            time.sleep(3)
        else:
            raise TimeoutError("comparison warehouse not open")
        sqlschema = t.db + ".SQLJOB_" + t.release
        definitions = [views(t)[key] for key in ("SV01", "SV06")]
        for v in definitions:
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
                if not k.startswith(("ACTIONS_", "GITHUB_", "SNOWFLAKE_"))
            }
            env.update(
                DBT_ENV_SECRET_SERVER=account,
                DBT_ENV_SECRET_JOB=token(),
                DBT_SEND_ANONYMOUS_USAGE_STATS="false",
            )
            run = subprocess.run(
                ["dbt", "build", "--target", "dev", "--profiles-dir", d],
                cwd=d,
                env=env,
                timeout=85,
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
            if len(results) != 2 or any(x["status"] != "success" for x in results):
                raise ValueError("dbt incomplete")
            print("dbt models", len(results))
        for path in ("SQLJOB", "DBTJOB"):
            install(c, t, path)
        for v in definitions:
            query = re.search(r"SQL '(SELECT [^']+)'", v["ddl"])[1]
            hashes = []
            for path in ("SQLJOB", "DBTJOB"):
                rows = c.execute(
                    query.replace(t.ai + ".", t.db + "." + path + "_" + t.release + ".")
                    + " order by all"
                ).fetchall()
                hashes.append(digest(rows))
                print(v["name"].split(".")[-1], path, len(rows), hashes[-1], c.sfqid)
            if not rows or len(set(hashes)) != 1:
                raise ValueError("different outputs")


if __name__ == "__main__":
    main()
