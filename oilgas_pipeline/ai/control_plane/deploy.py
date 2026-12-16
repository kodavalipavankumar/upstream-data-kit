"""Compatible control migration under the protected owner. No activation via this module."""

import argparse
import os

from ai.control_plane.evidence import PLANE, _owner
from ai.release.snapshot import digest
from ai.release.verify import reader_session
from ops.session import script


def route(run):
    _owner(run, "PROD_CONSUMER")
    rows = run.sql(
        "select release_id,digest,endpoint from " + PLANE + "CONSUMER_ROUTE"
    ).fetchall()
    if len(rows) > 1:
        raise PermissionError("ambiguous route")
    return rows[0] if rows else None


def install(run):
    _owner(run, "RELEASE_OWNER")
    script(run, "ai/control_plane/install.sql")

    def pointer():
        rows = run.sql(
            "select release_id,digest,endpoint,pending_op from "
            + PLANE
            + "ACTIVE_RELEASE where environment='PROD'"
        ).fetchall()
        if len(rows) != 1 or rows[0][3] is not None:
            raise PermissionError("reconcile existing route before migration")
        return rows[0]

    before = pointer()
    tables = run.rows("show tables in schema OILGAS_OPS.CONTROL_PLANE")
    if not tables or any(r["owner"] != "OILGAS_RELEASE_OWNER" for r in tables):
        raise PermissionError("foreign control owner")
    columns = run.rows("describe table " + PLANE + "ACTIVE_RELEASE")
    if any(c["name"] == "VERIFY_OP" for c in columns) and run.sql(
        "select verify_op from " + PLANE + "ACTIVE_RELEASE where environment='PROD'"
    ).fetchone() != (None,):
        raise PermissionError("provisional activation")
    script(run, "ops/serving.sql")
    if pointer() != before:
        raise PermissionError("route changed during migration")
    for name in (
        "SEALED_RELEASE_MANIFEST",
        "VALIDATION_ATTESTATION",
        "HARNESS_POLICY",
        "ACTIVE_RELEASE",
        "RELEASE_OPERATIONS",
        "ROUTE_SMOKE",
        "ROUTE_AUTHORIZATIONS",
    ):
        if any(
            r["grantee_name"] != "OILGAS_RELEASE_OWNER"
            and not (
                (
                    name in {"ACTIVE_RELEASE", "RELEASE_OPERATIONS"}
                    and r["privilege"] == "SELECT"
                    and r["grantee_name"] == "OILGAS_PROD_PROMOTE"
                )
                or (
                    name == "HARNESS_POLICY"
                    and r["privilege"] == "SELECT"
                    and r["grantee_name"] == "OILGAS_VALIDATOR"
                )
                or (
                    name in {"VALIDATION_ATTESTATION", "ROUTE_SMOKE"}
                    and r["privilege"] == "INSERT"
                    and r["grantee_name"] == "OILGAS_VALIDATOR"
                )
            )
            for r in run.rows("show grants on table " + PLANE + name)
        ):
            raise PermissionError("excess grant on " + name)
    route_state = run.sql(
        "select release_id,digest,endpoint from " + PLANE + "CONSUMER_ROUTE"
    ).fetchall()
    if route_state != ([before[:3]] if before[0] else []):
        raise PermissionError("route changed or ineligible after migration")
    return digest(before)


def main():
    from ai.release.package import checkout
    from ops.account import control_grants, serving_grants
    from ops.allowance import lease
    from ops.session import session

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["install", "grants"])
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    identity = os.environ["REVIEWED_SHA"]
    checkout(identity)
    op = "control-" + args.step + "-" + identity
    if args.step == "install":
        with reader_session("owner", op, dict(commit=identity), args.attempt) as (
            run,
            hold,
        ):
            hold.check()
            print("Control migrated", install(run), run.cur.sfqid)
    else:
        with (
            lease(op, "validation", binding=identity, attempt=args.attempt) as hold,
            session() as admin,
        ):
            admin.deadline = hold.deadline
            if admin.sql("select current_account()").fetchone() != (
                os.environ["OILGAS_LOCATOR"],
            ):
                raise PermissionError("wrong administrative account")
            receipts = []
            for statement in (*control_grants(), *serving_grants()):
                hold.check()
                admin.sql(statement)
                receipts.append(admin.cur.sfqid)
            print("Scoped grants", digest(receipts))


if __name__ == "__main__":
    main()
