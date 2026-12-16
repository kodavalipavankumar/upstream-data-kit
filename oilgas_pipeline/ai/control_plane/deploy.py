"""Promotion and rollback under separate sessions using the protected journal as authority."""

import re
from ai.control_plane.evidence import (
    PLANE,
    _owner,
    definition,
    transition,
    smoke,
    reconcile,
)
from ai.release.snapshot import digest


def route(run):
    _owner(run, "PROD_CONSUMER")
    rows = run.sql(
        "select release_id,digest,endpoint from " + PLANE + "CONSUMER_ROUTE"
    ).fetchall()
    if len(rows) > 1:
        raise PermissionError("ambiguous route")
    return rows[0] if rows else None


def move(
    promoter,
    validator,
    consumer,
    owner,
    op,
    prior,
    graph,
    expected,
    inspect,
    probe,
    *,
    rollback=False,
):
    """Use the independently deployed validator's live inventory and frozen smoke runner.

    inspect(validator, graph) must re-read all dependency types. probe(consumer, endpoint,
    operation, digest) runs the real consumer suite and supplies case-bound receipts.
    No intake of a candidate-supplied status file. Journal recovery never repeats a commit.
    """
    if not re.fullmatch("[a-zA-Z0-9_-]{1,64}", op) or graph["release"] in (
        "R0001",
        "R0002",
    ):
        raise ValueError("target or operation")
    rid = graph["release"]
    if prior is not None and prior[0] in (rid, "R0001", "R0002"):
        raise ValueError("prior route")
    _owner(validator, "VALIDATOR")
    _owner(owner, "RELEASE_OWNER")
    _owner(promoter, "PROD_PROMOTE")
    _owner(consumer, "PROD_CONSUMER")

    def eligible():
        item = definition(graph, inspect(validator, graph), expected)
        target = (
            rid,
            digest(item),
            "OILGAS_GOLD_PROD.AI_"
            + rid
            + ".MASTER_ORCHESTRATOR!"
            + item["master_version"],
        )
        rows = owner.sql(
            "select release_id,digest,endpoint from "
            + PLANE
            + "ELIGIBLE_RELEASE where release_id=%s",
            params=(rid,),
        ).fetchall()
        if rows != [target]:
            raise PermissionError("ineligible or stale target")
        return target

    target = eligible()
    old = prior[0] if prior else None

    def change(action):
        return transition(
            promoter, op, old, rid, target[1], action, prior[1] if prior else None
        )

    def verify():
        if eligible() != target or route(consumer) != target:
            raise PermissionError("consumer or dependency drift")

    seen = set()

    def evidence():
        result = probe(consumer, target[2], op, target[1])
        from ai.control_plane.evidence import validate_smoke

        validate_smoke(op, target[1], result)
        identifiers = {r["request_id"] for r in result.values()}
        if seen & identifiers:
            raise PermissionError("reused smoke observation")
        seen.update(identifiers)
        return result

    state = reconcile(promoter, op)
    action = "ROLLBACK" if rollback else "PREPARE"
    if state != "NOT_STARTED":
        history = promoter.sql(
            "select expected_prior,requested,request_digest,phase from "
            + PLANE
            + "RELEASE_OPERATIONS where operation_id=%s order by recorded_at",
            params=(op,),
        ).fetchall()
        if promoter.sql(
            "select distinct prior_digest from "
            + PLANE
            + "RELEASE_OPERATIONS where operation_id=%s",
            params=(op,),
        ).fetchall() != [(prior[1] if prior else None,)]:
            raise PermissionError("prior digest drift")
        if history[0] != (old, rid, target[1], action):
            raise PermissionError("operation binding")
        if state == "RECHECK_SMOKE_OR_ABORT":
            # Never guess whether a write whose response was lost succeeded.
            change("ABORT")
            state = reconcile(promoter, op)
        if state == "VERIFY_PRIOR_OR_QUARANTINE":
            if route(consumer) != prior:
                raise PermissionError("prior is no longer available")
            return dict(operation=op, status="ABORTED", route=prior)
        if state != "VERIFY_CONSUMER_OR_ROLL_BACK":
            raise PermissionError("unknown state")
    else:
        if route(consumer) != prior:
            raise PermissionError("prior mismatch")
        try:
            change(action)
            if route(consumer) is not None:
                raise PermissionError("serving during transition")
            before = evidence()
            if eligible() != target:
                raise PermissionError("changed before commit")
            smoke(validator, op, target[1], before)
            change("COMMIT")
        except Exception:
            state = reconcile(promoter, op)
            if state == "RECHECK_SMOKE_OR_ABORT":
                change("ABORT")
                if (
                    reconcile(promoter, op) != "VERIFY_PRIOR_OR_QUARANTINE"
                    or route(consumer) != prior
                ):
                    raise PermissionError("abort requires investigation")
            if state != "VERIFY_CONSUMER_OR_ROLL_BACK":
                raise
    try:
        verify()
        after = evidence()
        verify()
    except Exception:
        # Quarantine only the failed digest. Never automatically restore a withdrawn prior graph.
        owner.sql(
            "insert into "
            + PLANE
            + "CURRENT_REVOCATIONS(object_hash,effective_at,reason) select %s,current_timestamp(),%s",
            params=(target[1], "post-commit verification failed " + op),
        )
        if route(consumer) is not None:
            raise PermissionError("verify emergency disablement")
        raise
    return dict(operation=op, status="VERIFIED", route=target, proof=digest(after))
