"""Publish bounded grants and live inventory observations from separate workers."""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
from uuid import uuid4

from ai.ci.semantic import Target
from ai.control_plane.broker import policy, private_path
from ai.control_plane.inventory import _sign, _key, roots
from ai.control_plane.evidence import PLANE
from ai.control_plane.trust import AttestedReader, read, signed
from ai.release.snapshot import digest, canonical
from ai.release.verify import verify, observe, reader_session
from ops.custody import (
    VALIDATOR,
    CONSUMER,
    STRUCTURED,
    DOCS,
    READERS,
    _audit,
    statements,
    surplus,
)
from ops.allowance import lease
from ops.session import session


def _publish(name, signed_body):
    p = Path(os.environ["OILGAS_" + name])
    if (
        not p.is_absolute()
        or p.is_symlink()
        or p.parent != private_path("MONITOR_DIR", directory=True)
    ):
        raise PermissionError("private observation output")
    from ai.control_plane.trust import atomic

    archive = p.with_name(
        digest(signed_body["body"]["payload"]) + ".state"
        if name == "FRESHNESS"
        else digest(signed_body) + ".grants"
    )
    try:
        atomic(archive, signed_body)
    except FileExistsError:
        if read(archive) != signed_body:
            raise PermissionError("monitor archive conflict") from None
    tmp = p.with_name("." + uuid4().hex)
    try:
        with tmp.open("xb") as stream:
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            stream.write(canonical(signed_body))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def memberships(run):
    """Check direct user rights as well as assigned, inherited and future grants."""
    result = {}
    for role in sorted(READERS):
        rows = run.rows("show grants to user " + role + "_SVC")
        members = [r["role"] for r in rows if r.get("role")]
        if members != [role] or any(
            not r.get("role")
            and not (
                r["granted_on"] in {"DATABASE", "SCHEMA"}
                and str(r["name"]).upper().startswith("USER$")
            )
            for r in rows
        ):
            raise PermissionError("alternate roles or direct access")
        if run.rows("show future grants to role " + role + " include hierarchy"):
            raise PermissionError("inherited future grants")
        grants = run.rows("show grants to role " + role + " include hierarchy")
        if not grants or len(grants) >= 10000:
            raise PermissionError("ambiguous grant depth")
        for g in grants:
            name = g["name"] or ""
            kind = g["granted_on"]
            if (
                kind in {"SERVICE_ROLE", "INSTANCE_ROLE", "CLASS_ROLE", "ROLE"}
                or kind == "ACCOUNT"
                and (
                    g["privilege"]
                    in {
                        "MANAGE GRANTS",
                        "MONITOR USAGE",
                        "MONITOR EXECUTION",
                        "IMPERSONATE",
                    }
                    or role in {DOCS, STRUCTURED}
                    and g["privilege"].startswith("USE AI FUNCTION")
                )
                or name
                in {
                    "SNOWFLAKE.USAGE_VIEWER",
                    "SNOWFLAKE.GOVERNANCE_VIEWER",
                    "SNOWFLAKE.ACCOUNT_USAGE",
                }
                or role in {DOCS, STRUCTURED}
                and name.startswith(("SNOWFLAKE.CORTEX", "SNOWFLAKE.AI_FUNCTIONS"))
                or name.startswith("OILGAS_")
                and (
                    g["grantee_name"] != role
                    or str(g["grant_option"]).lower() != "false"
                    or kind in {"DBT_PROJECT", "GIT_REPOSITORY"}
                    or g["privilege"] in {"OWNERSHIP", "WRITE", "OPERATE", "MODIFY"}
                    or role != VALIDATOR
                    and (
                        name.startswith(
                            (
                                "OILGAS_SILVER_",
                                "OILGAS_BRONZE",
                                "OILGAS_GOLD_PROD.KNOWLEDGE.",
                            )
                        )
                        or name.startswith("OILGAS_OPS.")
                        and name
                        not in {
                            PLANE[:-1],
                            PLANE + "CONSUMER_ROUTE",
                            PLANE + "CANARY_ROUTE",
                            PLANE + "CALLER_ENTITLEMENTS",
                        }
                    )
                )
            ):
                raise PermissionError(
                    "unscoped or inherited inference, data or control"
                )
        result[role] = digest(
            sorted(
                (
                    g["grantee_name"],
                    g["granted_on"],
                    g["name"] or "",
                    g["privilege"],
                    str(g["grant_option"]),
                )
                for g in grants
            )
        )
    return result


def external_access(run, target, reader, *, grant):
    from ai.mcp.native import grants
    from ops.custody import _held

    required = grants(target, reader)
    if reader not in {VALIDATOR, CONSUMER} or not required:
        raise PermissionError("connector role")
    missing = required - _held(run, reader)
    changes = []
    if grant:
        for statement in statements(missing, reader):
            run.sql(statement)
            changes.append(run.cur.sfqid)
    if required - _held(run, reader):
        raise PermissionError("missing connector permissions")
    return changes


def privileges(run, owner, lane, operation, rules):
    from ai.mcp.native import inspect_integration

    graph = owner["graph"]
    target = Target("PROD", graph["release"])
    role = VALIDATOR if lane == "validation" else CONSUMER
    if any(_audit(run, graph, {role}).values()):
        raise PermissionError("missing grant")
    memberships(run)
    tenant = next(iter(rules["subjects"].values()))["tenant"]
    rights = run.sql(
        "select tenant_id,scope_name,policy_hash from "
        + PLANE
        + "CALLER_POLICY where role_name=%s and principal=%s and release_digest=%s and lane=%s "
        "and account_locator=current_account() and expires_at>current_timestamp()",
        params=(
            role,
            role + "_SVC",
            owner["seal"],
            "validation" if lane == "validation" else "active",
        ),
    ).fetchall()
    if sorted(rights) != sorted(
        (tenant, scope, digest(owner["policy"])) for scope in owner["policy"]["scopes"]
    ):
        raise PermissionError("live caller entitlement")
    if lane != "validation":
        rows = run.sql(
            "select digest,pending_op,verify_op from "
            + PLANE
            + "ACTIVE_RELEASE where environment='PROD'"
        ).fetchall()
        if (
            len(rows) != 1
            or rows[0][0] != owner["seal"]
            or (rows[0][1] or "") != operation
        ):
            raise PermissionError("inactive broker")
        if (
            not rows[0][1]
            and not rows[0][2]
            and surplus(run.rows("show grants to role " + CONSUMER), graph["release"])
        ):
            raise PermissionError("revoke superseded access")
    integration = inspect_integration(run, target, owner["external"])
    changed = external_access(run, target, role, grant=True)
    if any(_audit(run, graph, {role}).values()) or not integration["query"]:
        raise PermissionError("incomplete authority")
    return dict(
        effective=memberships(run),
        integration=digest(integration),
        changed=changed,
        query=run.cur.sfqid,
    )


def check_observation(original, current):
    stable = set(original) - {"queries", "search", "examples"}
    if (
        set(original) != set(current)
        or any(digest(original[k]) != digest(current[k]) for k in stable)
        or set(original["queries"].values()) & set(current["queries"].values())
        or not current["queries"]
        or set(current["queries"]) != set(original["queries"])
        or not current["search"]
        or set(original["search"]) != set(current["search"])
        or set(original["examples"]) != set(current["examples"])
    ):
        raise PermissionError("drift or replay")
    for k, s in current["search"].items():
        prior = original["search"][k]
        if (
            not s["ready"]
            or s["embedding"] != prior["embedding"]
            or s["corpus"] != prior["corpus"]
            or not s["probes"]
            or set(s["probes"]) != set(prior["probes"])
            or set(s["probes"].values()) & set(prior["probes"].values())
        ):
            raise PermissionError("search drift")


def independent(run, hold, args, owner, original):
    import duckdb
    from ai.mcp.native import readback

    with duckdb.connect(str(private_path("REFERENCE_DB")), read_only=True) as local:
        live = observe(run, args.directory, args.dbt, local, owner["expected"], hold)
    check_observation(original, live)
    target = Target("PROD", owner["graph"]["release"])
    hold.check()
    native = readback(run, target, owner["external"])
    rows = run.sql(
        "select release_id,digest,endpoint from "
        + PLANE
        + "OBSERVED_ROUTES where lane=%s and operation_id=%s",
        params=(args.lane, args.operation),
    ).fetchall()
    endpoint = (
        target.ai
        + ".MASTER_ORCHESTRATOR!"
        + live["versions"]["MASTER_ORCHESTRATOR"]["version"]
    )
    if rows != [(target.release, owner["seal"], endpoint)] or not native["query"]:
        raise PermissionError("route validation")
    hold.check()
    return dict(
        endpoint=endpoint,
        query=run.cur.sfqid,
        grants=live["grants"],
        versions=digest(live["versions"]),
        native=digest(native),
        probe=digest(live),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["privileges", "observe"])
    parser.add_argument("seal")
    parser.add_argument("directory", type=Path)
    parser.add_argument("dbt", type=Path)
    parser.add_argument(
        "--lane", required=True, choices=["active", "canary", "validation"]
    )
    parser.add_argument("--operation", default="")
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    if bool(args.operation) != (args.lane == "canary") or not re.fullmatch(
        "[a-zA-Z0-9_-]{0,64}", args.operation
    ):
        parser.error("operation is required only for canary")
    keys = roots()
    account = os.environ["OILGAS_LOCATOR"]
    reader = AttestedReader(
        private_path("INVENTORIES", directory=True),
        keys["owner"],
        keys["validator"],
        account,
    )
    owner, original = reader.load(args.seal)
    candidate, graph, _ = verify(args.directory, args.dbt)
    if candidate != owner["candidate"] or graph != owner["graph"]:
        raise PermissionError("different package")
    rules = policy(reader, args.seal, args.lane)
    base = dict(
        lane=args.lane,
        operation=args.operation,
        seal=args.seal,
        binding=digest(rules),
        inventory=digest(owner),
        commit=candidate["commit"],
        serving=owner["expected"]["runtime"]["serving"],
        external=digest(owner["external"]),
    )
    now = datetime.now(timezone.utc)
    expiry = min(
        now + timedelta(seconds=rules["fresh_seconds"]),
        *(
            datetime.fromisoformat(read(p)["body"]["expires"])
            for p in (
                private_path("BROKER_POLICY"),
                reader.directory / args.seal / "owner.json",
                reader.directory / args.seal / "validator.json",
            )
        ),
    )
    op = "fresh-" + args.action + "-" + digest(base)
    if args.action == "privileges":
        key = _key("owner", keys)
        with (
            lease(
                op, "validation", binding=candidate["commit"], attempt=args.attempt
            ) as hold,
            session() as run,
        ):
            run.deadline = hold.deadline
            if run.sql("select current_account()").fetchone() != (account,):
                raise PermissionError("account")
            run.sql("use warehouse OILGAS_PROD_QUERY_WH")
            result = privileges(run, owner, args.lane, args.operation, rules)
            hold.check()
        dest, kind = "GRANT_OBSERVATION", "live-grants"
    else:
        key = _key("validator", keys)
        receipt = read(private_path("GRANT_OBSERVATION"))
        evidence = signed(receipt, keys["owner"], "live-grants", account)
        if (
            any(evidence[k] != v for k, v in base.items())
            or not evidence["query"]
            or set(evidence["effective"]) != READERS
        ):
            raise PermissionError("unrelated privilege observation")
        expiry = min(expiry, datetime.fromisoformat(receipt["body"]["expires"]))
        with reader_session("validator", op, candidate, args.attempt) as (run, hold):
            result = independent(run, hold, args, owner, original)
        result["privileges"] = digest(receipt)
        dest, kind = "FRESHNESS", "live-state"
    proof = _sign(key, kind, account, expiry.isoformat(), dict(**base, **result))
    _publish(dest, proof)
    print(args.action, digest(proof), expiry.isoformat())


if __name__ == "__main__":
    main()
