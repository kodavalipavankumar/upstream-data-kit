"""Full DEV candidate job. GitHub issues OIDC only on an isolated candidate branch checked against main."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlparse
import requests
import yaml

from ai.ci.semantic import Target, ROOT
from ai.release.package import package, write_bundle, sha
from ai.release.delivery import Candidate
from ai.release.inventory import inventory
from ai.release.snapshot import digest


def oidc():
    env = os.environ
    if (
        env.get("GITHUB_REF") != "refs/heads/lab-candidate"
        or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
    ):
        raise PermissionError("candidate branch only")
    url = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
    parsed = urlparse(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(
        ".actions.githubusercontent.com"
    ):
        raise PermissionError("issuer endpoint")
    response = requests.get(
        url,
        params={"audience": env["OILGAS_AUDIENCE"]},
        headers={"Authorization": "Bearer " + env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]},
        timeout=10,
        allow_redirects=False,
    )
    if response.status_code != 200:
        raise PermissionError("OIDC unavailable")
    return response.json()["value"]


def build(manifest, folder):
    role = "OILGAS_DEV_CI"
    dev = {
        "type": "snowflake",
        "account": os.environ["SNOWFLAKE_ACCOUNT"],
        "user": os.environ["SNOWFLAKE_USER"],
        "authenticator": "workload_identity",
        "workload_identity_provider": "OIDC",
        "token": "{{ env_var('DBT_ENV_SECRET_OILGAS') }}",
        "role": role,
        "warehouse": "OILGAS_DEV_QUERY_WH",
        "database": "OILGAS_GOLD_DEV",
        "schema": "MART",
        "threads": 2,
    }
    profile = {"oilgas": {"target": "dev", "outputs": {"dev": dev}}}
    args = json.loads((folder / "rendered/dbt-args.json").read_text())
    if sha(folder / "rendered/dbt-args.json") != manifest["rendered"]["dbt-args.json"]:
        raise ValueError("changed dbt command")
    with TemporaryDirectory() as temp:
        (Path(temp) / "profiles.yml").write_text(yaml.safe_dump(profile))
        subprocess.run(
            ["dbt", *args, "--profiles-dir", temp],
            check=True,
            cwd=ROOT / "dbt",
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith(("ACTIONS_", "GITHUB_", "SNOWFLAKE_", "DBT_"))
                },
                "DBT_ENV_SECRET_OILGAS": oidc(),
                "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
            },
            timeout=900,
        )
    results = ROOT / "dbt/target/run_results.json"
    runs = json.loads(results.read_text(encoding="utf8"))["results"]
    if not runs or any(x["status"] not in ("success", "pass") for x in runs):
        raise ValueError("dbt incomplete")
    resolved = inventory(results.parent, "dev", manifest["release"])
    if resolved["vars"] != manifest["config"]:
        raise ValueError("build configuration")
    (folder / "dbt-inventory.json").write_text(json.dumps(resolved), encoding="utf8")
    return {
        "manifest": resolved["manifest"],
        "results": resolved["results"],
        "graph": digest(resolved["nodes"]),
    }


def main():
    import snowflake.connector

    env = os.environ
    if (
        env["REVIEWED_SHA"] != env["GITHUB_SHA"]
        or env["OILGAS_DEV_ALLOWED"] != "true"
        or env["SNOWFLAKE_USER"] != "OILGAS_DEV_CI_SVC"
        or env["OILGAS_AUDIENCE"] != "oilgas-dev-" + env["GITHUB_REPOSITORY_ID"]
    ):
        raise PermissionError("approval mismatch")
    target = Target("DEV", env["RELEASE_ID"])
    mode = "dbt"
    if target.release == "R0001" or env.get("MODE", "dbt") != "dbt":
        raise ValueError("mode")
    files, m = package(
        target,
        env["SNAPSHOT"],
        env["AS_OF"],
        commit=env["REVIEWED_SHA"],
        corpus=env["CORPUS"],
        thin=False,
        mode=mode,
    )
    folder = ROOT / "reports" / "DEV" / target.release / mode
    artifact = write_bundle(folder, files, m)
    with snowflake.connector.connect(
        account=env["SNOWFLAKE_ACCOUNT"],
        user=env["SNOWFLAKE_USER"],
        role="OILGAS_DEV_CI",
        warehouse="OILGAS_DEV_QUERY_WH",
        authenticator="WORKLOAD_IDENTITY",
        workload_identity_provider="OIDC",
        token=oidc(),
        session_parameters={
            "QUERY_TAG": "OILGAS_DEV_" + target.release,
            "STATEMENT_TIMEOUT_IN_SECONDS": 120,
        },
    ) as con:
        cur = con.cursor()
        candidate = Candidate(cur, m, folder, env["SNAPSHOT"])
        from ai.ci.full import reviewed, deploy

        corpus = reviewed(cur, target, m["corpus"], m["config"]["as_of"])
        candidate.snapshot()
        artifacts = build(m, folder)
        receipt = deploy(candidate, ROOT / "dbt/target", folder, corpus)
        print(
            json.dumps(
                dict(
                    state="CANDIDATE",
                    artifact=artifact,
                    dbt=artifacts,
                    versions=receipt["pins"],
                    deployment=digest(receipt),
                    closure=receipt["closure"],
                    semantic_queries=len(receipt["examples"]),
                    documents=len(receipt["documents"]),
                )
            )
        )


if __name__ == "__main__":
    main()
