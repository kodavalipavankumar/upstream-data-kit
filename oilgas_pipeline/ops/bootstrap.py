"""Idempotent new account foundation for the verified project. No warehouse resume."""

from ops.session import session, ROLES, SERVICES, script, sf, safe_message

from ops.preflight import MARK, check


def foundation(r):
    check(r)
    existing = {x["name"]: x for x in r.rows("show roles like 'OILGAS%'")}
    for suffix in ROLES:
        role = "OILGAS_" + suffix
        if role in existing:
            if existing[role]["comment"] != MARK:
                raise PermissionError("role collision " + role)
        else:
            r.sql(f"create role {role} comment='{MARK}'", "bootstrap role")
        if suffix not in SERVICES and suffix not in {"DATA_LOADER", "SECURITY_ADMIN"}:
            r.sql(f"grant role {role} to user {r.user}", "human role assignment")
    users = {x["name"]: x for x in r.rows("show users like 'OILGAS%'")}
    for suffix in SERVICES:
        role = "OILGAS_" + suffix
        user = role + "_SVC"
        if user in users:
            if users[user]["comment"] != MARK or users[user]["type"] != "SERVICE":
                raise PermissionError("service user collision")
        else:
            r.sql(
                f"create user {user} type=service default_role={role} default_secondary_roles=() disabled=true comment='{MARK}'",
                "service principal",
            )
        r.sql(f"grant role {role} to user {user}", "dedicated role")
    r.sql(
        """create resource monitor if not exists OILGAS_V3_LIMIT with credit_quota=2
              frequency=NEVER start_timestamp=IMMEDIATELY triggers
              on 75 percent do suspend on 90 percent do suspend_immediate""",
        "trial warehouse monitor",
    )
    for env in ["DEV", "PROD"]:
        db = "OILGAS_GOLD_" + env

        class Scoped:
            def sql(self, sql, label):
                if sql.strip().upper().startswith("CREATE ROLE"):
                    return
                if sql.strip().upper().startswith("CREATE WAREHOUSE"):
                    sql = sql.rstrip("; \r\n") + f" COMMENT='{MARK}'"
                return r.sql(sql, label)

        script(Scoped(), "ai/bootstrap/01_account.sql", env=env, db=db)
        for kind in ["QUERY", "INDEX"]:
            wh = f"OILGAS_{env}_{kind}_WH"
            r.sql(
                f"alter warehouse {wh} set resource_monitor=OILGAS_V3_LIMIT auto_suspend=60 auto_resume=false statement_timeout_in_seconds=90 statement_queued_timeout_in_seconds=10",
                "warehouse limits",
            )
        r.sql(f"grant usage on database {db} to role OILGAS_RELEASE_OWNER")
    r.sql("grant usage on database OILGAS_OPS to role OILGAS_RELEASE_OWNER")
    r.sql("grant usage on warehouse OILGAS_DEV_QUERY_WH to role OILGAS_COST_READER")
    r.sql(
        "grant database role SNOWFLAKE.ORGANIZATION_BILLING_VIEWER to role OILGAS_COST_READER"
    )
    print("foundation installed")
    print("project roles", len(r.rows("show roles like 'OILGAS%'")))
    print(
        "services",
        [
            (x["name"], x["disabled"], x["default_role"])
            for x in r.rows("show users like 'OILGAS%'")
        ],
    )
    print(
        "warehouse guard",
        [
            (x["name"], x["state"], x["auto_resume"], x["resource_monitor"])
            for x in r.rows("show warehouses like 'OILGAS%'")
            if x["name"].endswith(("_QUERY_WH", "_INDEX_WH"))
        ],
    )
    print(
        "monitor",
        [
            (x["name"], x["remaining_credits"])
            for x in r.rows("show resource monitors")
            if x["name"] == "OILGAS_V3_LIMIT"
        ],
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--restored-snapshot",
        help="matching frozen Bronze manifest on an isolated rebuild",
    )
    with session(restored_snapshot=parser.parse_args().restored_snapshot) as run:
        try:
            foundation(run)
        except sf.Error as e:
            print("bootstrap failed", safe_message(e), run.cur.sfqid)
            raise SystemExit(1) from None
