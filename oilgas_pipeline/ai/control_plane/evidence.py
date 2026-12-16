"""Trusted runner helpers. Deploy from the separately reviewed control checkout."""

from ai.release.closure import validate_observed
from ai.release.snapshot import digest, canonical
from ai.evals.runtime import catalog
from datetime import datetime, timezone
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
    rows = run.sql(
        "select digest,definition=parse_json(%s) from "
        + PLANE
        + "SEALED_RELEASE_MANIFEST where release_id=%s",
        params=(canonical(item).decode(), graph["release"]),
    ).fetchall()
    if rows == [(digest(item), True)]:
        return digest(item)
    if rows:
        raise ValueError("release ID in use")
    run.sql(
        "insert into "
        + PLANE
        + "SEALED_RELEASE_MANIFEST(release_id,digest,definition,actor) "
        "select %s,%s,parse_json(%s),current_user()",
        params=(graph["release"], digest(item), canonical(item).decode()),
    )
    return digest(item)


def validate_revision(history, revision, previous, pinned, checksum, primary, receipt):
    """Accept a retry only when the durable row is byte-bound to this proof."""
    head = None
    seen = set()
    for index, (
        seal,
        policy,
        number,
        proof,
        cases,
        parent,
        actor,
        expires,
    ) in enumerate(history, 1):
        if (
            (seal, policy, number, parent, actor)
            != (checksum, pinned, index, head, "OILGAS_VALIDATOR_SVC")
            or proof in seen
            or cases in seen
        ):
            raise PermissionError("attestation chain")
        if index == revision:
            if (
                (proof, cases, parent) == (receipt, primary, previous)
                and len(history) == revision
                and expires > datetime.now(timezone.utc)
            ):
                return False
            raise PermissionError("conflicting attestation")
        if expires > datetime.now(timezone.utc):
            raise PermissionError("unexpired attestation")
        head = proof
        seen.update((proof, cases))
    if (
        len(history) + 1 != revision
        or previous != head
        or primary in seen
        or receipt in seen
    ):
        raise PermissionError("unapproved or reused validation")
    return True


def attest(run, graph, observed, expected, harness, scores, proofs, *, supplement=None):
    if int(graph["release"][1:]) <= 8:
        raise PermissionError("immutable historical seal")
    _owner(run, "VALIDATOR")
    item = definition(graph, observed, expected)
    checksum = digest(item)

    def history():
        return run.sql(
            "select digest,harness_hash,revision,evidence_hash,primary_hash,previous_hash,actor,expires_at from "
            + PLANE
            + "VALIDATED_IDS where release_id=%s order by revision",
            params=(graph["release"],),
        ).fetchall()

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
    rows = run.sql(
        "select harness_hash,revision,previous_hash,approved_at,expires_at from "
        + PLANE
        + "HARNESS_POLICY where release_digest=%s order by revision",
        params=(checksum,),
    ).fetchall()
    if not rows or [r[1] for r in rows] != list(range(1, len(rows) + 1)):
        raise PermissionError("missing or duplicate revision")
    policy, revision, previous, approved, expires = rows[-1]
    pinned = verify(item, proofs, supplement, after=approved if revision > 1 else None)
    replay = supplement["replay"]["body"]
    if (
        pinned != policy
        or datetime.fromisoformat(replay["issued"]) < approved
        or expires <= datetime.now(timezone.utc)
    ):
        raise PermissionError("untrusted validator or custodian")
    end = min(
        [expires]
        + [
            datetime.fromisoformat(supplement[x]["body"]["expires"])
            for x in ("replay", "freeze", "blind")
        ]
    )
    primary = digest(proofs)
    receipt = digest([proofs, supplement])
    identity = revision, previous, pinned, checksum, primary, receipt
    if not validate_revision(history(), *identity):
        return receipt
    run.sql(
        "insert into "
        + PLANE
        + "VALIDATION_ATTESTATION(release_id,digest,harness_hash,evidence_hash,actor,observed_definition,expires_at,revision,previous_hash,primary_hash) "
        "select %s,%s,%s,%s,current_user(),parse_json(%s),to_timestamp_tz(%s),%s,%s,%s",
        params=(
            graph["release"],
            digest(item),
            pinned,
            receipt,
            canonical(item).decode(),
            end.isoformat(),
            revision,
            previous,
            primary,
        ),
    )
    if validate_revision(history(), *identity):
        raise PermissionError("attestation readback")
    return receipt


def smoke(run, op, checksum, observations, lane="validation"):
    """Record consumer evidence only for the tested digest and the active operation."""
    _owner(run, "VALIDATOR")
    validate_smoke(op, checksum, observations)
    if lane not in {"validation", "canary", "active"} or any(
        x["lane"] != lane for x in observations.values()
    ):
        raise PermissionError("smoke lane")

    def current():
        return run.sql(
            "select digest,evidence_hash,actor from "
            + PLANE
            + "SMOKE_IDS where operation_id=%s and lane=%s",
            params=(op, lane),
        ).fetchall()

    expected = [(checksum, digest(observations), "OILGAS_VALIDATOR_SVC")]
    rows = current()
    if rows == expected:
        return
    if rows:
        raise PermissionError("conflicting smoke")
    run.sql(
        "insert into "
        + PLANE
        + "ROUTE_SMOKE(operation_id,digest,evidence_hash,lane,actor) select %s,%s,%s,%s,current_user()",
        params=(op, checksum, digest(observations), lane),
    )
    if current() != expected:
        raise PermissionError("smoke readback")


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
    if action not in {
        "PREPARE",
        "ROLLBACK",
        "ABORT",
        "COMMIT",
        "CONFIRM",
        "QUARANTINE",
        "VERIFY",
    }:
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
        "select release_id,digest,coalesce(pending_op,verify_op) from "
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
    phases = [r[3] for r in rows[1:]]
    if len(rows) == 2 and pending in (None, op):
        if rows[1][3] == "COMMIT" and (active, checksum) == (new, target):
            return "VERIFY_CONSUMER_OR_ROLL_BACK"
        if rows[1][3] == "ABORT" and active == old and pending is None:
            return "VERIFY_PRIOR_OR_QUARANTINE"
    if (active, checksum) == (new, target):
        if phases == ["COMMIT", "CONFIRM"] and pending == op:
            return "VERIFY_ACTIVE_OR_QUARANTINE"
        if phases == ["COMMIT", "CONFIRM", "VERIFY"] and pending is None:
            return "VERIFIED"
        if (
            phases in (["COMMIT", "QUARANTINE"], ["COMMIT", "CONFIRM", "QUARANTINE"])
            and pending is None
        ):
            return "QUARANTINED"
    raise ValueError("competing operation or route drift")
