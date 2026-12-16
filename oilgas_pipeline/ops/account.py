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
    for name in ("SQLJOB", "DBTJOB"):
        schema = f"{t.db}.{name}_{t.release}"
        yield f"CREATE SCHEMA {schema} WITH MANAGED ACCESS;"
        yield f"GRANT USAGE, CREATE SEMANTIC VIEW, CREATE AGENT ON SCHEMA {schema} TO ROLE {role};"
        yield f"CREATE STAGE {schema}.ARTIFACTS ENCRYPTION=(TYPE='SNOWFLAKE_SSE');"
        yield f"GRANT READ, WRITE ON STAGE {schema}.ARTIFACTS TO ROLE {role};"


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
    for table in ("VALIDATION_ATTESTATION", "ROUTE_SMOKE"):
        yield f"GRANT INSERT ON TABLE {plane}.{table} TO ROLE OILGAS_VALIDATOR;"
    yield f"GRANT USAGE ON PROCEDURE {plane}.MOVE_ROUTE(VARCHAR,VARCHAR,VARCHAR,VARCHAR,VARCHAR) TO ROLE OILGAS_PROD_PROMOTE;"
    yield f"GRANT SELECT ON VIEW {plane}.CONSUMER_ROUTE TO ROLE OILGAS_PROD_CONSUMER;"


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "phase", choices=["git", "candidate", "full", "compare", "identity", "control"]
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
        print(*control_grants(), sep="\n")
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
