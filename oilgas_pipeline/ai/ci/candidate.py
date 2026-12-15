"""Full DEV candidate job shared by GitHub and a private Azure Pipelines agent."""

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


def server_key(env):
    if (
        env.get("GITHUB_ACTIONS")
        or env.get("TF_BUILD", "").lower() != "true"
        or env.get("BUILD_SOURCEBRANCH") != "refs/heads/main"
        or env.get("BUILD_REASON") != "Manual"
        or env.get("REVIEWED_SHA") != env.get("BUILD_SOURCEVERSION")
        or not env.get("OILGAS_KEY_PASSPHRASE")
    ):
        raise PermissionError("trusted Server runner required")
    path = Path(env["OILGAS_SECURE_FILE"]).resolve(strict=True)
    temporary = Path(env["AGENT_TEMPDIRECTORY"]).resolve(strict=True)
    if (
        not path.is_relative_to(temporary)
        or path.is_relative_to(ROOT.parent)
        or not path.is_file()
    ):
        raise PermissionError("use an isolated Secure File")
    return str(path)


def build(manifest, folder, *, key=None):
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
    if key:
        for field in ("token", "workload_identity_provider"):
            del dev[field]
        dev.update(
            authenticator="snowflake_jwt",
            private_key_path=key,
            private_key_passphrase="{{ env_var('DBT_ENV_SECRET_OILGAS') }}",
        )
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
                    if not k.startswith(
                        (
                            "ACTIONS_",
                            "GITHUB_",
                            "SNOWFLAKE_",
                            "DBT_",
                            "OILGAS_",
                            "SYSTEM_",
                        )
                    )
                },
                "DBT_ENV_SECRET_OILGAS": os.environ["OILGAS_KEY_PASSPHRASE"]
                if key
                else oidc(),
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
    key = server_key(env) if env.get("TF_BUILD", "").lower() == "true" else None
    if (
        (not key and env["REVIEWED_SHA"] != env["GITHUB_SHA"])
        or env["OILGAS_DEV_ALLOWED"] != "true"
        or env["SNOWFLAKE_USER"] != "OILGAS_DEV_CI_SVC"
        or (
            not key
            and env["OILGAS_AUDIENCE"] != "oilgas-dev-" + env["GITHUB_REPOSITORY_ID"]
        )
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
    credentials = (
        dict(
            authenticator="SNOWFLAKE_JWT",
            private_key_file=key,
            private_key_file_pwd=env["OILGAS_KEY_PASSPHRASE"],
        )
        if key
        else dict(
            authenticator="WORKLOAD_IDENTITY",
            workload_identity_provider="OIDC",
            token=oidc(),
        )
    )
    with snowflake.connector.connect(
        account=env["SNOWFLAKE_ACCOUNT"],
        user=env["SNOWFLAKE_USER"],
        role="OILGAS_DEV_CI",
        warehouse="OILGAS_DEV_QUERY_WH",
        **credentials,
        session_parameters={
            "QUERY_TAG": "OILGAS_DEV_" + target.release,
            "STATEMENT_TIMEOUT_IN_SECONDS": 120,
        },
    ) as con:
        cur = con.cursor()
        candidate = Candidate(cur, m, folder, env["SNAPSHOT"])
        from ai.ci.full import reviewed, deploy

        corpus = reviewed(cur, target, m["corpus"], m["config"]["as_of"])
        if cur.execute("LIST " + candidate.stage + "/").fetchall():
            for kind in (
                "agents",
                "semantic views",
                "cortex search services",
                "procedures",
                "user functions",
                "mcp servers",
            ):
                from ops.session import records

                live = records(cur.execute("show " + kind + " in schema " + target.ai))
                if any(
                    str(x.get("is_builtin", "N")).upper() not in {"Y", "TRUE"}
                    for x in live
                ):
                    raise PermissionError("reconcile existing " + kind)
            candidate.verify_snapshot()
        else:
            candidate.snapshot()
        artifacts = build(m, folder, key=key)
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
