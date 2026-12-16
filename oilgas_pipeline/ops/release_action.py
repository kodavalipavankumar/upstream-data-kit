"""One actor and one database action per dispatch. Never use a builder login here."""

import argparse
from contextlib import contextmanager
import os
import re

from ai.control_plane.evidence import (
    PLANE,
    validate_smoke,
    smoke,
    reconcile,
    transition,
)
from ai.control_plane.qualification import check, identifier
from ai.control_plane.trust import read, signed
from ai.release.snapshot import digest
from ai.release.verify import reader_session
from ops.allowance import lease
from ops.lifecycle import load, pending
from ops.protected import inventory, private
from ops.session import Run, sf


def journal(run, op, old, rid, seal, rollback):
    state = reconcile(run, op)
    if state != "NOT_STARTED":
        rows = run.sql(
            "select expected_prior,prior_digest,requested,request_digest,phase from "
            + PLANE
            + "RELEASE_OPERATIONS where operation_id=%s order by recorded_at",
            params=(op,),
        ).fetchall()
        before = (old["release"], old["digest"]) if old else (None, None)
        check(
            rows
            and all(r[:4] == (*before, rid, seal) for r in rows)
            and rows[0][-1] == ("ROLLBACK" if rollback else "PREPARE"),
            "operation collision",
        )
    return state


@contextmanager
def promoter(plan, name, attempt):
    connection = os.environ["OILGAS_PROMOTER_CONNECTION"]
    check(re.fullmatch("[a-zA-Z0-9_-]+", connection), "protected connection")
    op = plan["operation"]
    with (
        lease(
            "move-" + op + "-" + name,
            "validation",
            binding=plan["sha"],
            attempt=attempt,
        ) as hold,
        sf.connect(
            connection_name=connection,
            role="OILGAS_PROD_PROMOTE",
            warehouse="OILGAS_PROD_QUERY_WH",
            login_timeout=12,
            network_timeout=30,
            client_session_keep_alive=False,
            enable_server_session_keep_alive_auto_detection=False,
            session_parameters=dict(
                QUERY_TAG="OILGAS_MOVE_" + op,
                STATEMENT_TIMEOUT_IN_SECONDS=45,
                STATEMENT_QUEUED_TIMEOUT_IN_SECONDS=5,
            ),
        ) as con,
    ):
        r = Run(con)
        r.role = "OILGAS_PROD_PROMOTE"
        r.deadline = hold.deadline
        r.sql("use secondary roles none")
        loc, org, account, role, user = r.sql(
            "select current_account(),current_organization_name(),current_account_name(),current_role(),current_user()"
        ).fetchone()
        check(
            loc == os.environ["OILGAS_LOCATOR"]
            and os.environ["SNOWFLAKE_ACCOUNT"].upper() in {loc, org + "-" + account}
            and role == r.role
            and user == os.environ["OILGAS_PROMOTER_USER"]
            and user
            not in {
                "OILGAS_PROD_DEPLOY_SVC",
                "OILGAS_VALIDATOR_SVC",
                "OILGAS_PROD_CONSUMER_SVC",
            },
            "promoter identity",
        )
        hold.check()
        yield r


def proof(data, target, lane):
    _, account, plan, _, keys, folder = data
    file, stage_name = {
        "validation": ("PRE_SMOKE", "validation-score"),
        "canary": ("POST_SMOKE", "consumer-score"),
        "active": ("ACTIVE_SMOKE", "active-score"),
    }[lane]
    record = read(private(file))
    stage = signed(
        read(folder / (stage_name + ".json")),
        keys["validator"],
        "stage",
        account,
    )
    check(
        stage["target"] == target
        and stage["scores"] == digest(record)
        and stage["operation"] == plan["operation"],
        "unsigned smoke",
    )
    validate_smoke(plan["operation"], target, record)
    check(
        all(r["lane"] == lane and identifier(r["request_id"]) for r in record.values()),
        "wrong smoke path",
    )
    return record


def apply(run, name, plan, target):
    rid, op, old = plan["release"], plan["operation"], plan["prior"]
    rollback = plan["action"] == "rollback"

    def state():
        return journal(run, op, old, rid, target, rollback)

    before = state()
    if name == "reconcile":
        return before
    pending_state = "RECHECK_SMOKE_OR_ABORT"
    committed = "VERIFY_CONSUMER_OR_ROLL_BACK"
    aborted = "VERIFY_PRIOR_OR_QUARANTINE"
    exposed = "VERIFY_ACTIVE_OR_QUARANTINE"
    if name == "recover":
        if before == pending_state:
            name = "abort"
        elif before in {committed, exposed}:
            name = "quarantine"
        else:
            return before
    phase, want, after = {
        "begin": ("ROLLBACK" if rollback else "PREPARE", "NOT_STARTED", pending_state),
        "commit": ("COMMIT", pending_state, committed),
        "abort": ("ABORT", pending_state, aborted),
        "quarantine": (
            "QUARANTINE",
            exposed if before == exposed else committed,
            "QUARANTINED",
        ),
        "confirm": ("CONFIRM", committed, exposed),
        "verify": ("VERIFY", exposed, "VERIFIED"),
    }[name]
    if before != after:
        check(before == want, "competing action")
        transition(
            run,
            op,
            old["release"] if old else None,
            rid,
            target,
            phase,
            old["digest"] if old else None,
        )
        check(state() == after, "transition readback")
    return after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "name",
        choices=[
            "begin",
            "record",
            "commit",
            "confirm",
            "verify",
            "record-canary",
            "record-active",
            "recover",
            "reconcile",
            "abort",
            "revoke",
        ],
    )
    parser.add_argument("mode", choices=["promote", "rollback", "renew"])
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    emergency = args.name in {"recover", "abort", "revoke", "reconcile"}
    data = load(args.mode, recovery=emergency)
    plan = data[2]
    next_step, link, target = pending(data, recovery=emergency)
    name = args.name
    actor = (
        "validator"
        if name.startswith("record")
        else "owner"
        if name == "revoke"
        else "promoter"
    )
    check(
        os.environ.get("OILGAS_ACTOR") == actor
        and target
        and (name == next_step or emergency),
        "actor or unexpected step",
    )
    op = plan["operation"]
    if name == "revoke":
        check(os.environ.get("OILGAS_ACTOR") == "owner", "emergency actor")
        with reader_session(
            "owner", "revoke-" + op, dict(commit=plan["sha"]), args.attempt
        ) as (run, hold):
            hold.check()
            check(
                run.sql(
                    "select digest from "
                    + PLANE
                    + "SEALED_RELEASE_MANIFEST where release_id=%s",
                    params=(plan["release"],),
                ).fetchall()
                == [(target,)],
                "wrong quarantine",
            )
            run.sql(
                "insert into "
                + PLANE
                + "CURRENT_REVOCATIONS(object_hash,effective_at,reason) select %s,current_timestamp(),%s",
                params=(target, "quarantine " + op),
            )
            check(
                not run.sql(
                    "select 1 from " + PLANE + "CONSUMER_ROUTE where digest=%s",
                    params=(target,),
                ).fetchall(),
                "failed disable",
            )
            print("Quarantined", run.cur.sfqid)
        return
    if not emergency:
        owner, observed, item = inventory(target)
        check(
            item["release"] == plan["release"]
            and item["commit"] == plan["sha"]
            and digest(owner["candidate"]) == plan["evidence"]["artifact"],
            "deployment drift",
        )
    if name.startswith("record"):
        lane = {
            "record": "validation",
            "record-canary": "canary",
            "record-active": "active",
        }[name]
        records = proof(data, target, lane)
        with reader_session(
            "validator", "smoke-" + lane + "-" + op, owner["candidate"], args.attempt
        ) as (run, hold):
            hold.check()
            check(
                run.sql(
                    "select release_id,digest,operation_id from "
                    + PLANE
                    + "OBSERVED_ROUTES where lane=%s",
                    params=(lane,),
                ).fetchall()
                == [(plan["release"], target, op if lane == "canary" else "")],
                "wrong smoke route",
            )
            smoke(run, op, target, records, lane)
            print("Validated", lane, run.cur.sfqid, digest(records))
        return
    if name in {"commit", "confirm", "verify"}:
        lanes = ["validation", "canary", "active"][
            : {"commit": 1, "confirm": 2, "verify": 3}[name]
        ]
        proofs = [proof(data, target, lane) for lane in lanes]
        for field in ("request_id", "trace", "observed", "evidence"):
            ids = [r[field] for group in proofs for r in group.values()]
            check(len(ids) == len(set(ids)), "reused evidence")
    with promoter(plan, name, args.attempt) as run:
        result = apply(run, name, plan, target)
        print(name, result, run.cur.sfqid, digest([op, target, link]))


if __name__ == "__main__":
    main()
