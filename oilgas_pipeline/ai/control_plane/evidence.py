"""Trusted runner helpers. Deploy from the separately reviewed control checkout."""

from ai.release.closure import validate_observed
from ai.release.snapshot import digest, canonical
from ai.evals.runtime import catalog
import re

PLANE = "OILGAS_OPS.CONTROL_PLANE."


def definition(graph, observed, expected):
    if graph["release"] == "R0001":
        raise PermissionError("defective baseline")
    dependencies = validate_observed(graph, observed, expected)
    extension = {}
    if "review_digest" in graph:
        from ai.control_plane.trust import runtime

        cfg = runtime(graph, expected)
        dependencies = sorted(
            set(dependencies)
            | {digest(cfg), digest(graph), digest(expected)}
            | {
                v
                for v in cfg.values()
                if isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v)
            }
        )
        extension = {"runtime": cfg}
    return dict(
        **extension,
        release=graph["release"],
        environment="PROD",
        source=graph["config"]["source_snapshot"],
        corpus=graph["corpus"],
        commit=graph["commit"],
        graph=digest(graph),
        inventory=digest(expected),
        master_version=observed["versions"]["MASTER_ORCHESTRATOR"]["version"],
        dependencies=dependencies,
        ready=True,
        sealed=True,
    )


def _owner(run, role):
    if run.role != "OILGAS_" + role:
        raise PermissionError("wrong control role")
    run.sql("use secondary roles none")
    user, actual = run.sql("select current_user(),current_role()").fetchone()
    if actual != run.role or (role == "VALIDATOR" and user != "OILGAS_VALIDATOR_SVC"):
        raise PermissionError("wrong principal")


def seal(run, graph, observed, expected):
    if "review_digest" not in graph or graph["release"] in ("R0001", "R0002"):
        raise PermissionError("immutable historical seal")
    _owner(run, "RELEASE_OWNER")
    item = definition(graph, observed, expected)
    if run.sql(
        "select count(*) from " + PLANE + "SEALED_RELEASE_MANIFEST where release_id=%s",
        params=(graph["release"],),
    ).fetchone()[0]:
        raise ValueError("release ID in use")
    run.sql(
        "insert into "
        + PLANE
        + "SEALED_RELEASE_MANIFEST(release_id,digest,definition,actor) "
        "select %s,%s,parse_json(%s),current_user()",
        params=(graph["release"], digest(item), canonical(item).decode()),
    )
    return digest(item)


def attest(run, graph, observed, expected, harness, scores, proofs, *, supplement=None):
    if graph["release"] in ("R0001", "R0002"):
        raise PermissionError("immutable historical seal")
    _owner(run, "VALIDATOR")
    item = definition(graph, observed, expected)
    if run.sql(
        "select count(*) from " + PLANE + "VALIDATED_IDS where release_id=%s",
        params=(graph["release"],),
    ).fetchone()[0]:
        raise PermissionError("duplicate attestation")
    cases, suites = catalog()
    if not all(cases[k].get("question") for k in suites["holdout"]):
        raise PermissionError("protected validation catalog required")
    if (
        not re.fullmatch("[0-9a-f]{64}", harness)
        or set(scores) != set(cases)
        or set(proofs) != set(scores)
        or set(scores.values()) != {"PASS"}
    ):
        raise ValueError("incomplete release gate")
    for key, proof in proofs.items():
        if (
            proof["case"] != key
            or proof["manifest"] != digest(item)
            or proof["harness"] != harness
            or proof["score"] != scores[key]
            or not proof.get("request_id")
            or not re.fullmatch("[0-9a-f]{64}", proof["evidence"])
        ):
            raise ValueError("misbound case")
    if len({p["request_id"] for p in proofs.values()}) != len(cases):
        raise ValueError("replayed proof")
    from ai.control_plane.qualification import verify

    if harness != item["runtime"]["harness"]:
        raise PermissionError("harness")
    pinned = verify(item, proofs, supplement)
    if run.sql("select harness_hash from " + PLANE + "HARNESS_POLICY").fetchall() != [
        (pinned,)
    ]:
        raise PermissionError("untrusted validator or custodian")
    run.sql(
        "insert into "
        + PLANE
        + "VALIDATION_ATTESTATION(release_id,digest,harness_hash,evidence_hash,actor,observed_definition,expires_at) "
        "select %s,%s,%s,%s,current_user(),parse_json(%s),to_timestamp_tz(%s)",
        params=(
            graph["release"],
            digest(item),
            pinned,
            digest([proofs, supplement]),
            canonical(item).decode(),
            supplement["replay"]["body"]["expires"],
        ),
    )


def smoke(run, op, checksum, observations):
    """Record consumer evidence only for the tested digest and the active operation."""
    _owner(run, "VALIDATOR")
    validate_smoke(op, checksum, observations)
    run.sql(
        "insert into "
        + PLANE
        + "ROUTE_SMOKE(operation_id,digest,evidence_hash) select %s,%s,%s",
        params=(op, checksum, digest(observations)),
    )


def validate_smoke(op, checksum, observations):
    _, suites = catalog()
    if (
        set(observations) != set(suites["post_promote"])
        or any(
            row.get("case") != case
            or row.get("score") != "PASS"
            or row.get("manifest") != checksum
            or row.get("operation") != op
            or not row.get("request_id")
            or not re.fullmatch("[0-9a-f]{64}", row.get("evidence", ""))
            for case, row in observations.items()
        )
        or len({row["request_id"] for row in observations.values()})
        != len(observations)
    ):
        raise ValueError("smoke evidence")


def transition(run, op, prior, rid, checksum, action, prior_digest=None):
    if (
        (prior is None) != (prior_digest is None)
        or prior is not None
        and not re.fullmatch("[0-9a-f]{64}", prior_digest)
    ):
        raise PermissionError("prior digest")
    _owner(run, "PROD_PROMOTE")
    if rid in ("R0001", "R0002"):
        raise PermissionError("defective baseline")
    if action not in {"PREPARE", "ROLLBACK", "ABORT", "COMMIT"}:
        raise ValueError("unknown action")
    row = run.sql(
        "call " + PLANE + "MOVE_ROUTE_V2(%s,%s,%s,%s,%s,%s)",
        params=(op, prior, rid, checksum, action, prior_digest),
    ).fetchone()
    if row != (action,):
        raise ValueError("reconcile journal")
    return run.cur.sfqid


def reconcile(run, op):
    """Read-only restart decision after a timeout. Never infer success from the client error."""
    _owner(run, "PROD_PROMOTE")
    ((active, checksum, pending),) = run.sql(
        "select release_id,digest,pending_op from "
        + PLANE
        + "ACTIVE_RELEASE where environment='PROD'"
    ).fetchall()
    rows = run.sql(
        "select expected_prior,requested,request_digest,phase from "
        + PLANE
        + "RELEASE_OPERATIONS where operation_id=%s order by recorded_at",
        params=(op,),
    ).fetchall()
    if not rows and pending is None:
        return "NOT_STARTED"
    if (
        not rows
        or any(r[:3] != rows[0][:3] for r in rows)
        or rows[0][3] not in ("PREPARE", "ROLLBACK")
    ):
        raise ValueError("ambiguous history")
    old, new, target, _ = rows[0]
    if len(rows) == 1 and pending == op and active == old:
        return "RECHECK_SMOKE_OR_ABORT"
    if len(rows) == 2 and pending is None:
        if rows[1][3] == "COMMIT" and (active, checksum) == (new, target):
            return "VERIFY_CONSUMER_OR_ROLL_BACK"
        if rows[1][3] == "ABORT" and active == old:
            return "VERIFY_PRIOR_OR_QUARANTINE"
    raise ValueError("competing operation or route drift")
