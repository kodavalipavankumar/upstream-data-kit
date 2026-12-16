"""One GitHub job, read-only repository token and a separate Git-only OIDC principal."""

import os
import re
from urllib.parse import urlparse
import requests
import snowflake.connector as sf
from ops.allowance import lease


def sync(env):
    endpoint = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
    parts = urlparse(endpoint)
    sha = env["EXPECTED_SHA"]
    if (
        env["GITHUB_EVENT_NAME"] != "workflow_dispatch"
        or env["GITHUB_REF"] != "refs/heads/main"
        or sha != env["GITHUB_SHA"]
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or parts.scheme != "https"
        or not (parts.hostname or "").endswith(".actions.githubusercontent.com")
        or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", env["GITHUB_REPOSITORY"])
    ):
        raise PermissionError("dispatch context")
    with lease("sync", "sync", binding=sha) as hold:
        _sync(env, sha, endpoint, hold)


def _sync(env, sha, endpoint, hold):
    hold.check()
    issuer = requests.get(
        endpoint,
        headers={"Authorization": "Bearer " + env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]},
        params={"audience": env["OILGAS_AUDIENCE"]},
        allow_redirects=False,
        timeout=10,
    )
    if issuer.status_code != 200:
        raise PermissionError("OIDC unavailable")
    from ai.ci.identity import verify

    assertion = verify(issuer.json()["value"], env, "sync")
    role = "OILGAS_GIT_SYNC"
    reader = env.pop("REPOSITORY_READER")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{24,1024}", reader):
        raise ValueError("credential format")
    repo = "OILGAS_OPS.GIT.OILGAS_REPO"
    origin = "https://github.com/" + env["GITHUB_REPOSITORY"] + ".git"
    reader_fqn = "OILGAS_OPS.GIT_AUTH.READER"
    step = "OIDC"
    try:
        hold.check()
        with sf.connect(
            account=env["SNOWFLAKE_ACCOUNT"],
            user=role + "_SVC",
            role=role,
            authenticator="WORKLOAD_IDENTITY",
            workload_identity_provider="OIDC",
            token=assertion,
            login_timeout=25,
            network_timeout=45,
            enable_server_session_keep_alive_auto_detection=False,
            session_parameters={
                "QUERY_TAG": "OILGAS_SYNC_" + sha,
                "STATEMENT_TIMEOUT_IN_SECONDS": min(90, max(1, int(hold.remaining()))),
            },
        ) as db:
            cur = db.cursor()
            cur.execute("use secondary roles none")
            if cur.execute("select current_role(),current_user()").fetchone() != (
                role,
                role + "_SVC",
            ):
                raise PermissionError("principal mismatch")
            print("Verified Git-only role", cur.sfqid)
            step = "rotate job credential"
            hold.check()
            try:
                cur.execute(f"alter secret {reader_fqn} set password=%s", (reader,))
                hold.check()
                step = "create repository"
                cur.execute(
                    f"create git repository if not exists {repo} api_integration=OILGAS_GITHUB_INTEGRATION git_credentials={reader_fqn} origin='{origin}'"
                )
                step = "fetch repository"
                hold.check()
                cur.execute("alter git repository " + repo + " fetch")
                print("Fetch", cur.sfqid)
            finally:
                cur.execute(f"alter secret {reader_fqn} set password='inactive'")
            step = "verify SHA"
            hold.check()
            rows = cur.execute(
                f"list @{repo}/commits/{sha}/oilgas_pipeline/dbt/dbt_project.yml"
            ).fetchall()
            if len(rows) != 1 or not rows[0][0].endswith("/dbt_project.yml"):
                raise ValueError("commit read failed")
            print("Read pinned dbt project", sha, cur.sfqid)
    except sf.Error as exc:
        print("Snowflake failure", step, exc.errno, exc.sqlstate, exc.sfqid)
        raise SystemExit(1) from None


if __name__ == "__main__":
    sync(os.environ)
