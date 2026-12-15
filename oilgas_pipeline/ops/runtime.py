"""Short-lived restricted identities for the personal lab, no stored service keys."""

from contextlib import contextmanager
from base64 import b64encode
from pathlib import Path
import os
import json
import time
import sys
import subprocess
import tempfile
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization as ser
from ops.preflight import MARK
from ops.session import HERE, OUT, Run, SERVICES, sf
from ai.release.snapshot import sha


@contextmanager
def principal(admin, role, *, server_bindings=False):
    if role not in SERVICES or admin.role != "ACCOUNTADMIN":
        raise PermissionError("unknown role")
    name = "OILGAS_" + role
    user = name + "_SVC"
    (row,) = [u for u in admin.rows("show users like 'OILGAS%'") if u["name"] == user]
    if (
        row["comment"] != MARK
        or row["type"] != "SERVICE"
        or row["default_role"] != name
        or str(row["disabled"]).lower() != "true"
        or any(
            str(row[k]).lower() != "false"
            for k in ("has_rsa_public_key", "has_workload_identity", "has_password")
        )
    ):
        raise PermissionError("not an inactive project-only identity")
    # Cortex may initialize a private user database. Permit only those four intrinsic grants.
    home = "USER$" + user
    implicit = {
        ("DATABASE", home, "USAGE"),
        ("DATABASE", home, "CREATE SCHEMA"),
        ("SCHEMA", home + ".LOCAL", "OWNERSHIP"),
        ("SCHEMA", home + ".PUBLIC", "OWNERSHIP"),
    }
    grants = admin.rows(f"show grants to user {user}")
    if [
        x["role"]
        for x in grants
        if (x["granted_on"], x["name"], x["privilege"]) not in implicit
    ] != [name]:
        raise PermissionError("unexpected privileges")
    key = rsa.generate_private_key(65537, 2048)
    public = b64encode(
        key.public_key().public_bytes(
            ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
        )
    ).decode()
    der = key.private_bytes(
        ser.Encoding.DER, ser.PrivateFormat.PKCS8, ser.NoEncryption()
    )
    db_env = "DEV" if role.startswith("DEV_") else "PROD"
    wh = f"OILGAS_{db_env}_QUERY_WH"
    try:
        admin.sql(
            f"alter user {user} set rsa_public_key='{public}' disabled=false",
            "temporary service identity",
        )
        con = sf.connect(
            account=os.environ["SNOWFLAKE_ACCOUNT"],
            user=user,
            role=name,
            private_key=der,
            paramstyle="qmark" if server_bindings else "pyformat",
            warehouse=wh,
            login_timeout=20,
            network_timeout=120,
            enable_server_session_keep_alive_auto_detection=False,
            session_parameters={
                "QUERY_TAG": "OILGAS_V3_" + role,
                "STATEMENT_TIMEOUT_IN_SECONDS": 90,
                "STATEMENT_QUEUED_TIMEOUT_IN_SECONDS": 10,
            },
        )
        try:
            run = Run(con)
            run.role = name
            run.sql("use secondary roles none")
            if run.sql("select current_user(), current_role()").fetchone() != (
                user,
                name,
            ):
                raise PermissionError("unexpected service")
            yield run, der
        finally:
            con.close()
    finally:
        if admin.role != "ACCOUNTADMIN":
            admin.deadline = None
            admin.switch("ACCOUNTADMIN")
        try:
            admin.sql(f"alter user {user} set disabled=true", "disable service")
        finally:
            admin.sql(
                f"alter user {user} unset rsa_public_key",
                "remove temporary service key",
            )


def build(
    run,
    der,
    target,
    checkout,
    operation,
    source,
    as_of,
    select=(),
    corpus=False,
    semantic=False,
    semantic_change="create",
):
    role = "OILGAS_DEV_CI" if target.env == "DEV" else "OILGAS_PROD_DEPLOY"
    if run.role != role or not run.deadline or not operation.isidentifier():
        raise PermissionError("invalid build window")
    snapshot = HERE.parent / "oilgas_output" / "snapshots" / (source + ".json")
    if sha(snapshot) != source:
        raise ValueError("source checksum")
    expected = json.loads(snapshot.read_bytes())["files"]
    actual = {
        s["schema_name"] + "." + s["name"]: s["rows"]
        for s in run.rows("show tables in database OILGAS_BRONZE")
    }
    mismatch = [k for k, v in expected.items() if v["rows"] != actual.get(k)]
    print(
        "Bronze count comparison", len(actual), len(expected), mismatch[:10], flush=True
    )
    if mismatch:
        raise ValueError("Bronze drift")
    directory = OUT / operation
    directory.mkdir(exist_ok=False)
    name = target.env.lower()
    profile = dict(
        type="snowflake",
        account="{{ env_var('DBT_ENV_SECRET_LAB_ACCOUNT') }}",
        user=role + "_SVC",
        authenticator="snowflake_jwt",
        private_key="{{ env_var('DBT_ENV_SECRET_LAB_KEY') }}",
        role=role,
        warehouse=f"OILGAS_{target.env}_QUERY_WH",
        database=target.db,
        schema="MART",
        threads=4,
        query_tag="OILGAS_" + operation,
    )
    variables = dict(
        source_snapshot=source,
        as_of=as_of,
        release_id=target.release,
        enable_corpus=corpus,
    )
    if semantic_change != "create":
        if (
            target.env != "DEV"
            or semantic_change not in {"alter", "replace"}
            or not semantic
            or not select
        ):
            raise PermissionError("select a DEV migration")
        variables["semantic_change"] = semantic_change
    executable = Path(sys.executable).with_name("dbt.exe" if os.name == "nt" else "dbt")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("SNOWFLAKE_", "DBT_", "GITHUB_", "GH_"))
    }
    env.update(
        DBT_ENV_SECRET_LAB_ACCOUNT=os.environ["SNOWFLAKE_ACCOUNT"],
        DBT_ENV_SECRET_LAB_KEY=b64encode(der).decode(),
        DBT_TARGET_PATH=str(directory),
        DBT_LOG_PATH=str(directory / "logs"),
        DBT_SEND_ANONYMOUS_USAGE_STATS="false",
    )
    with tempfile.TemporaryDirectory() as temp:
        (Path(temp) / "profiles.yml").write_text(
            yaml.safe_dump({"oilgas": {"target": name, "outputs": {name: profile}}})
        )
        args = [
            str(executable),
            "build",
            "--target",
            name,
            "--profiles-dir",
            temp,
            "--no-use-colors",
            "--vars",
            json.dumps(variables),
        ]
        if not semantic:
            args.extend(["--exclude", "path:models/semantic"])
        if select:
            args.extend(["--select", *select])
        # Parsing the complete graph may outlast the 60-second idle timer.
        # Avoid auto-resume. Keep this window active only while the build runs.
        with subprocess.Popen(
            args,
            cwd=checkout / "dbt",
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            try:
                while True:
                    remaining = run.deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("dbt window elapsed")
                    try:
                        stdout, _ = proc.communicate(timeout=min(25, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        run.sql(
                            "select hash_agg(*) from OILGAS_BRONZE.CONTROL.SOURCE_FILE",
                            "build source check",
                        ).fetchone()
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
        result = proc
        lines = stdout.decode("utf8", "replace").splitlines()
        print(
            "dbt", result.returncode, [line[:250] for line in lines if "PASS=" in line]
        )
        if not (directory / "run_results.json").exists():
            print(
                [
                    line[:190]
                    for line in lines[-8:]
                    if len(line) < 300
                    and not any(
                        s in line.lower()
                        for s in ("password", "key", "token", "account")
                    )
                ]
            )
            raise RuntimeError("no dbt results")
    from collections import Counter

    results = json.loads((directory / "run_results.json").read_bytes())["results"]
    errors = [x for x in results if x["status"] in ("error", "fail")]
    print(Counter(x["status"] for x in results))
    for x in errors[:4]:
        print(x["unique_id"], x["message"][:350])
    return result.returncode == 0 and all(
        x["status"] in ("success", "pass") for x in results
    )
