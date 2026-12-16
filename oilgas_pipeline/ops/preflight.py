"""Read-only checks. Abort on unmanaged names, existing broad access or cost drift."""

from ops.session import ROLES, SERVICES

MARK = "Oilgas V3 personal lab"
WAREHOUSES = {f"OILGAS_{e}_{k}_WH" for e in ["DEV", "PROD"] for k in ["QUERY", "INDEX"]}


def restored_bronze(r, snapshot):
    import re
    import json
    from ai.release.snapshot import OUTPUT, sha

    if not re.fullmatch("[a-f0-9]{64}", snapshot):
        raise ValueError("snapshot digest")
    path = OUTPUT / "snapshots" / (snapshot + ".json")
    if sha(path) != snapshot:
        raise PermissionError("snapshot checksum")
    manifest = json.loads(path.read_bytes())
    expected = {
        name: x["rows"]
        for name, x in manifest["files"].items()
        if name not in manifest["excluded"]
    }
    rows = r.rows("show tables in database OILGAS_BRONZE")
    actual = {x["schema_name"] + "." + x["name"]: x["rows"] for x in rows}
    if not expected or any(actual.get(k) != n for k, n in expected.items()):
        raise PermissionError("restored Bronze count mismatch")
    if any(
        x["name"] == "MART"
        for env in ("DEV", "PROD")
        for x in r.rows("show schemas in database OILGAS_GOLD_" + env)
    ):
        raise PermissionError("use the original baseline check for a legacy account")


def check(r):
    if r.role != "ACCOUNTADMIN":
        raise PermissionError("requires full visibility of grant inventory")

    def audit(sql):
        if not sql.lower().startswith("show "):
            raise ValueError("metadata")
        return r.rows(sql)

    roles = {x["name"]: x for x in audit("show roles like 'OILGAS%'")}
    for name, row in roles.items():
        if name not in {"OILGAS_" + s for s in ROLES} or row.get("comment") != MARK:
            raise PermissionError("role name in use")
    users = audit("show users like 'OILGAS%'")
    for u in users:
        if (
            u["name"] not in {"OILGAS_" + s + "_SVC" for s in SERVICES}
            or u.get("comment") != MARK
            or u.get("type") != "SERVICE"
        ):
            raise PermissionError("unmanaged principal")
    if any("OILGAS" in str(row).upper() for row in audit("show grants to role PUBLIC")):
        raise PermissionError("PUBLIC project access")
    dbs = {x["name"] for x in audit("show databases like 'OILGAS%'")}
    base = {"OILGAS_BRONZE", "OILGAS_GOLD_DEV", "OILGAS_GOLD_PROD"}
    isolated = base | {"OILGAS_SILVER_DEV", "OILGAS_SILVER_PROD"}
    for db in sorted(
        base
        | (
            dbs
            & {"OILGAS_SILVER_DEV", "OILGAS_SILVER_PROD", "OILGAS_SILVER", "OILGAS_OPS"}
        )
    ):
        if audit("show future grants in database " + db):
            raise PermissionError("future grants")
        if not roles and db != "OILGAS_SILVER":
            grants = audit("show grants on database " + db)
            if (
                len(grants) != 1
                or grants[0]["privilege"] != "OWNERSHIP"
                or grants[0]["grantee_name"] != "ACCOUNTADMIN"
            ):
                raise PermissionError("database grant drift")
    if not roles:
        if dbs not in (base | {"OILGAS_SILVER"}, isolated):
            raise PermissionError("unexpected project database")
        for e in ("DEV", "PROD"):
            if {
                s["name"] for s in audit("show schemas in database OILGAS_GOLD_" + e)
            } != (
                {"INFORMATION_SCHEMA", "PUBLIC"}
                if dbs == isolated
                else {"INFORMATION_SCHEMA", "PUBLIC", "MART"}
            ):
                raise PermissionError("unmanaged schema")
            if dbs == isolated and {
                s["name"] for s in audit("show schemas in database OILGAS_SILVER_" + e)
            } != {"INFORMATION_SCHEMA", "PUBLIC"}:
                raise PermissionError("unmanaged Silver schema")
    monitors = audit("show resource monitors")
    for m in monitors:
        if m["name"] == "OILGAS_V3_LIMIT" and (
            not roles
            or float(m["credit_quota"]) not in (2, 6, 12)
            or m.get("suspend_at") != "75%"
            or m.get("suspend_immediately_at") != "90%"
            or m["frequency"] != "NEVER"
        ):
            raise PermissionError("monitor collision")
    for w in audit("show warehouses"):
        if w["name"] in WAREHOUSES and (
            not roles
            or w["state"] != "SUSPENDED"
            or w["size"] != "X-Small"
            or w.get("comment") != MARK
        ):
            raise PermissionError("warehouse collision")
    return dict(
        managed_roles=len(roles),
        managed_users=len(users),
        future_grants=0,
        public_grants=0,
    )


def role_audit(r):
    """Check campaign role separation using admin inventory, before activation."""
    roles = {x["name"]: x for x in r.rows("show roles like 'OILGAS%'")}
    if set(roles) != {"OILGAS_" + s for s in ROLES}:
        raise PermissionError("incomplete role set")
    for suffix in ROLES:
        name = "OILGAS_" + suffix
        members = r.rows("show grants of role " + name)
        grants = r.rows("show grants to role " + name)
        if suffix in SERVICES:
            if [(x["granted_to"], x["grantee_name"]) for x in members] != [
                ("USER", name + "_SVC")
            ]:
                raise PermissionError("role subscribers")
        if suffix in (
            "DEV_CI",
            "DEV_AUTHOR",
            "DEV_VALIDATOR",
            "DEV_COMPARE",
            "PROD_DEPLOY",
            "PROD_CONSUMER",
            "VALIDATOR",
            "DOCS_ONLY",
            "STRUCTURED_ONLY",
        ):
            denied = "_PROD" if suffix.startswith("DEV") else "_DEV"
            for grant in grants:
                if (
                    grant["granted_on"] == "ROLE"
                    or (
                        grant["granted_on"] == "ACCOUNT"
                        and not (
                            suffix == "PROD_CONSUMER"
                            and grant.get("privilege") == "USE AI FUNCTION AI_COMPLETE"
                            and str(grant.get("grant_option", "")).lower() == "false"
                        )
                    )
                    or denied in grant["name"].partition(".")[0]
                    or grant["name"].startswith("OILGAS_OPS.CONTROL_PLANE")
                    and suffix in {"DEV_CI", "PROD_DEPLOY", "DEV_AUTHOR"}
                ):
                    raise PermissionError("cross-role or protected grant")
    return len(roles)
