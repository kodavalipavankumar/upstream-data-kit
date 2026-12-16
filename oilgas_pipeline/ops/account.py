"""Render one scoped account operation at a time. No connection, secrets or automatic enables."""

import argparse
import re
from ai.ci.semantic import Target
from ai.release.package import bootstrap

from ai.ci.identity import JOBS


def identity(repository, repository_id, job, *, owner_id=None):
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repository, re.ASCII) or not re.fullmatch(
        "[1-9][0-9]*", repository_id
    ):
        raise ValueError("GitHub identity")
    role, branch, audience = JOBS[job]
    user = "OILGAS_" + role + "_SVC"
    if owner_id is not None:
        if not re.fullmatch("[1-9][0-9]*", owner_id):
            raise ValueError("immutable GitHub owner ID")
        owner, slug = repository.split("/")
        repository = f"{owner}@{owner_id}/{slug}@{repository_id}"
    return (
        f"ALTER USER {user} SET WORKLOAD_IDENTITY=(TYPE=OIDC ISSUER='https://token.actions.githubusercontent.com' "
        f"SUBJECT='repo:{repository}:ref:refs/heads/{branch}' OIDC_AUDIENCE_LIST=('oilgas-{audience}-{repository_id}'));",
        f"ALTER USER {user} SET DISABLED=FALSE;",
        f"ALTER USER {user} SET DISABLED=TRUE;",
        f"ALTER USER {user} UNSET WORKLOAD_IDENTITY;",
    )


def full_access(t):
    writer = "OILGAS_DEV_CI" if t.env == "DEV" else "OILGAS_PROD_DEPLOY"
    validator = "OILGAS_DEV_VALIDATOR" if t.env == "DEV" else "OILGAS_VALIDATOR"
    review = "OILGAS_DEV_AUTHOR" if t.env == "DEV" else "OILGAS_RELEASE_OWNER"
    for role in (writer, validator, review):
        yield f"GRANT USAGE ON DATABASE {t.db} TO ROLE {role};"
        yield f"GRANT USAGE ON SCHEMA {t.db}.KNOWLEDGE TO ROLE {role};"
        for table in ("APPROVED_REVISIONS", "REFERENCE_CHUNKS"):
            privileges = "SELECT, INSERT" if role == review else "SELECT"
            yield f"GRANT {privileges} ON TABLE {t.db}.KNOWLEDGE.{table} TO ROLE {role};"
    yield f"GRANT USAGE ON WAREHOUSE OILGAS_{t.env}_INDEX_WH TO ROLE {writer};"
    yield f"GRANT CREATE STAGE, CREATE CORTEX SEARCH SERVICE ON SCHEMA {t.ai} TO ROLE {writer};"
    if t.env == "DEV":
        yield f"GRANT CREATE MCP SERVER ON SCHEMA {t.ai} TO ROLE {writer};"
    for role in (writer, validator):
        yield f"GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE {role};"
    yield f"GRANT USAGE ON WAREHOUSE OILGAS_{t.env}_QUERY_WH TO ROLE {validator};"
    for schema in (t.ai, t.schema("MART"), t.schema("KNOWLEDGE")):
        yield f"GRANT USAGE ON SCHEMA {schema} TO ROLE {validator};"
    if int(t.release[1:]) > 8:
        from ai.knowledge.authorization import future
        from ai.ci.render import read

        future(t)
        yield f"GRANT USAGE, CREATE STAGE ON SCHEMA {t.db}.OPS TO ROLE {review};"
        yield f"GRANT READ ON STAGE {t.db}.OPS.WORK_{t.release} TO ROLE {review};"
        yield f"GRANT USAGE ON SCHEMA {t.db}.OPS TO ROLE {validator};"
        yield f"GRANT USAGE ON DATABASE OILGAS_SILVER_{t.env} TO ROLE {review};"
        for kind in ("QUERY", "INDEX"):
            yield f"GRANT USAGE ON WAREHOUSE OILGAS_{t.env}_{kind}_WH TO ROLE {review};"
        if t.env == "PROD":
            for role in (review, validator):
                yield f"GRANT USAGE ON DATABASE OILGAS_BRONZE TO ROLE {role};"
                for source in read("../dbt/models/sources.yml")["sources"]:
                    schema = source["schema"]
                    tables = [row["name"] for row in source["tables"]]
                    if not all(
                        re.fullmatch("[A-Z][A-Z0-9_]*", n) for n in [schema, *tables]
                    ):
                        raise ValueError("invalid Bronze reader scope")
                    yield f"GRANT USAGE ON SCHEMA OILGAS_BRONZE.{schema} TO ROLE {role};"
                    for name in tables:
                        yield f"GRANT SELECT ON TABLE OILGAS_BRONZE.{schema}.{name} TO ROLE {role};"
                yield f"GRANT SELECT ON TABLE OILGAS_BRONZE.CONTROL.LOAD_STATE TO ROLE {role};"


def comparison(t):
    if t.env != "DEV":
        raise PermissionError("DEV comparison only")
    role = "OILGAS_DEV_COMPARE"
    yield f"GRANT USAGE ON DATABASE {t.db} TO ROLE {role};"
    yield f"GRANT USAGE ON WAREHOUSE OILGAS_DEV_QUERY_WH TO ROLE {role};"
    yield f"GRANT USAGE ON SCHEMA {t.schema('MART')} TO ROLE {role};"
    from ops.lab import comparison_views
    from ai.ci.semantic import views

    resources = views(t)
    for name in sorted(
        {n.split(".")[-1] for k in comparison_views(t) for n in resources[k]["depends"]}
    ):
        yield f"GRANT SELECT ON TABLE {t.schema('MART')}.{name} TO ROLE {role};"
    if len(comparison_views(t)) > 2:
        yield f"GRANT USAGE ON SCHEMA {t.db}.OPS TO ROLE {role};"
        yield f"GRANT READ ON STAGE {t.db}.OPS.SEALED_{t.release} TO ROLE {role};"
    if int(t.release[1:]) > 8:
        for prefix in ("MANUAL", "SQL", "DBT"):
            schema = f"{t.db}.{prefix}_{t.release}"
            extras = {
                "MANUAL": ", CREATE AGENT",
                "SQL": "",
                "DBT": ", CREATE DBT PROJECT",
            }[prefix]
            yield f"CREATE SCHEMA {schema} WITH MANAGED ACCESS;"
            yield f"GRANT USAGE, CREATE SEMANTIC VIEW{extras} ON SCHEMA {schema} TO ROLE OILGAS_DEV_CI;"
            if prefix != "SQL":
                yield f"CREATE STAGE {schema}.ARTIFACTS ENCRYPTION=(TYPE='SNOWFLAKE_SSE');"
                yield f"GRANT READ, WRITE ON STAGE {schema}.ARTIFACTS TO ROLE OILGAS_DEV_CI;"
    for name in ("SQLJOB", "DBTJOB"):
        schema = f"{t.db}.{name}_{t.release}"
        yield f"CREATE SCHEMA {schema} WITH MANAGED ACCESS;"
        yield f"GRANT USAGE, CREATE SEMANTIC VIEW, CREATE AGENT ON SCHEMA {schema} TO ROLE {role};"
        yield f"CREATE STAGE {schema}.ARTIFACTS ENCRYPTION=(TYPE='SNOWFLAKE_SSE');"
        yield f"GRANT READ, WRITE ON STAGE {schema}.ARTIFACTS TO ROLE {role};"


def comparison_reader(t):
    """Post-deploy only. The builder cannot grant validation to itself."""
    from ai.control_plane.trust import read
    from ops.lab import validator_grants
    from ops.protected import private

    manifest = read(private("COMPARISON_BUNDLE") / "candidate.json")
    for privilege, kind, obj in validator_grants(t, manifest):
        yield f"GRANT {privilege} ON {kind} {obj} TO ROLE OILGAS_DEV_VALIDATOR;"


def control_grants():
    """Run after controller installation by the managed schema grant authority."""
    plane = "OILGAS_OPS.CONTROL_PLANE"
    for suffix in ("PROD_PROMOTE", "VALIDATOR", "PROD_CONSUMER"):
        role = "OILGAS_" + suffix
        yield f"GRANT USAGE ON DATABASE OILGAS_OPS TO ROLE {role};"
        yield f"GRANT USAGE ON SCHEMA {plane} TO ROLE {role};"
    yield "GRANT USAGE ON WAREHOUSE OILGAS_PROD_QUERY_WH TO ROLE OILGAS_PROD_CONSUMER;"
    for table in ("ACTIVE_RELEASE", "RELEASE_OPERATIONS"):
        yield f"GRANT SELECT ON TABLE {plane}.{table} TO ROLE OILGAS_PROD_PROMOTE;"
    yield f"GRANT SELECT ON TABLE {plane}.HARNESS_POLICY TO ROLE OILGAS_VALIDATOR;"
    yield "GRANT MONITOR ON WAREHOUSE OILGAS_PROD_QUERY_WH TO ROLE OILGAS_VALIDATOR;"
    for persona in ("STRUCTURED_ONLY", "DOCS_ONLY"):
        yield f"GRANT USAGE ON WAREHOUSE OILGAS_PROD_QUERY_WH TO ROLE OILGAS_{persona};"
    for table in ("VALIDATION_ATTESTATION", "ROUTE_SMOKE"):
        yield f"GRANT INSERT ON TABLE {plane}.{table} TO ROLE OILGAS_VALIDATOR;"
    for view in ("CONSUMER_ROUTE", "CANARY_ROUTE"):
        yield f"GRANT SELECT ON VIEW {plane}.{view} TO ROLE OILGAS_PROD_CONSUMER;"


def inference_grants():
    """The service needs Agents and AI_COMPLETE. Keep model access separate from control grants."""
    role = "OILGAS_PROD_CONSUMER"
    for capability in ("CORTEX_AGENT_USER", "CORTEX_ANALYST_USER", "AI_FUNCTIONS_USER"):
        yield f"GRANT DATABASE ROLE SNOWFLAKE.{capability} TO ROLE {role};"
    yield f"GRANT USE AI FUNCTION AI_COMPLETE ON ACCOUNT TO ROLE {role};"


def serving_grants():
    """Incremental managed access changes after installing serving.sql."""
    plane = "OILGAS_OPS.CONTROL_PLANE"
    yield "GRANT USAGE ON WAREHOUSE OILGAS_PROD_QUERY_WH TO ROLE OILGAS_PROD_PROMOTE;"
    yield f"GRANT SELECT ON VIEW {plane}.VALIDATED_IDS TO ROLE OILGAS_VALIDATOR;"
    for view in ("SMOKE_IDS", "OBSERVED_ROUTES"):
        yield f"GRANT SELECT ON VIEW {plane}.{view} TO ROLE OILGAS_VALIDATOR;"
    yield f"GRANT USAGE ON PROCEDURE {plane}.MOVE_ROUTE_V2(VARCHAR,VARCHAR,VARCHAR,VARCHAR,VARCHAR,VARCHAR) TO ROLE OILGAS_PROD_PROMOTE;"
    for suffix in ("VALIDATOR", "PROD_CONSUMER"):
        yield f"GRANT SELECT ON VIEW {plane}.CALLER_ENTITLEMENTS TO ROLE OILGAS_{suffix};"
    yield f"GRANT SELECT ON VIEW {plane}.VALIDATION_ROUTE TO ROLE OILGAS_VALIDATOR;"


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "phase",
        choices=[
            "git",
            "candidate",
            "full",
            "compare",
            "compare-reader",
            "identity",
            "control",
        ],
    )
    p.add_argument("env", choices=["DEV", "PROD"])
    p.add_argument("release")
    p.add_argument("repository")
    p.add_argument("--repository-id")
    p.add_argument("--owner-id", help="GitHub numeric owner ID for immutable subjects")
    p.add_argument("--legacy-subject", action="store_true")
    p.add_argument("--job", choices=JOBS)
    p.add_argument(
        "--step", choices=["bind", "open", "close", "unbind"], default="bind"
    )
    a = p.parse_args()
    t = Target(a.env, a.release)
    if a.phase == "control":
        print(*control_grants(), *serving_grants(), *inference_grants(), sep="\n")
    elif a.phase == "compare-reader":
        print(*comparison_reader(t), sep="\n")
    elif a.phase == "identity":
        if (a.owner_id is not None) == a.legacy_subject:
            p.error(
                "Specify the observed subject format with --owner-id or --legacy-subject"
            )
        if (
            not a.job
            or not a.repository_id
            or (t.env == "PROD") != (a.job == "production")
        ):
            p.error("require the matching environment, repository ID and job")
        print(
            identity(a.repository, a.repository_id, a.job, owner_id=a.owner_id)[
                ["bind", "open", "close", "unbind"].index(a.step)
            ]
        )
    elif a.phase in ("git", "candidate"):
        print(
            bootstrap(t, "https://github.com/" + a.repository + ".git")[
                1 if a.phase == "git" else 2
            ]
        )
    else:
        print(*list(full_access(t) if a.phase == "full" else comparison(t)), sep="\n")
