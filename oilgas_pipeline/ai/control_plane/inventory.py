"""Pair a live owner inventory with a separate validator observation and seal once.

Use the trusted control checkout. prepare signs only the owner's proposed inventory.
observe runs in the separate validator process with a read-only DuckDB reference.
seal verifies both proofs and the protected owner configuration before writing any
entitlements. check replays signatures offline. select reactivates the validator
slot of an eligible signed target without extending any original expiry or
altering the active consumer lane. No command promotes a release.

Private --config keys are model, paths, expires (aware ISO timestamp), revoked
(list of hashes), callers and external. Each caller has lane, principal, tenant,
scopes and expires. The external contract consists of SHA256 identifiers for
resource, issuer, provider_policy, deployment, tools and credential_binding.
Only caller-list hashes and nonsecret binding digests leave the owner channel.
"""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai.control_plane import evidence
from ai.control_plane.qualification import policy
from ai.control_plane.trust import (
    HEX,
    ROOT,
    AttestedReader,
    builds,
    read,
    runtime,
    signed,
)
from ai.mcp.contracts import resource, schema, TOOLS
from ai.release.snapshot import canonical, digest
from ai.release.verify import baseline, observe, reader_session, verify

SCOPES = {"structured", "operations", "completions", "knowledge", "mcp"}
ROLES = {"validation": "OILGAS_VALIDATOR", "active": "OILGAS_PROD_CONSUMER"}


def _now():
    return datetime.now(timezone.utc)


def _expires(timestamp):
    dt = datetime.fromisoformat(timestamp)
    if not dt.tzinfo or dt <= _now():
        raise PermissionError("expired or ambiguous policy")
    return dt.astimezone(timezone.utc)


def roots():
    return {
        actor: os.environ[f"OILGAS_{actor.upper()}_PUBLIC"]
        for actor in ("owner", "validator", "custodian")
    }


def _key(actor, authorities):
    if actor not in {"owner", "validator", "custodian"} or any(
        os.environ.get(f"OILGAS_{k.upper()}_SIGNING_FILE")
        for k in ("owner", "validator", "custodian", "promoter", "consumer")
        if k != actor
    ):
        raise PermissionError("signing authorities must be isolated")
    path = Path(os.environ[f"OILGAS_{actor.upper()}_SIGNING_FILE"])
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not path.is_file()
        or path.resolve().is_relative_to(ROOT.parent)
        or path.stat().st_size != 32
    ):
        raise PermissionError("protected Ed25519 binding required")
    key = Ed25519PrivateKey.from_private_bytes(path.read_bytes())
    if key.public_key().public_bytes_raw().hex() != authorities[actor]:
        raise PermissionError("signer mismatch")
    return key


def _sign(key, purpose, account, expires, payload):
    _expires(expires)
    body = dict(
        version="oilgas/1",
        purpose=purpose,
        audience=account,
        issued=_now().isoformat(),
        expires=expires,
        payload=payload,
    )
    return dict(body=body, signature=key.sign(canonical(body)).hex())


def caller_policy(config, review_expires):
    if set(config) != {"model", "paths", "expires", "revoked", "callers", "external"}:
        raise ValueError("owner contract keys")
    end = _expires(config["expires"])
    if end > datetime.combine(
        date.fromisoformat(review_expires) + timedelta(days=1),
        datetime.min.time(),
        tzinfo=timezone.utc,
    ):
        raise PermissionError("authorization outlives review")
    revoked = config["revoked"]
    if not isinstance(revoked, list) or not all(re.fullmatch(HEX, r) for r in revoked):
        raise ValueError("invalid revocation identity")
    seen = set()
    scopes = set()
    for row in config["callers"]:
        if set(row) != {"tenant", "lane", "principal", "scopes", "expires"}:
            raise ValueError("invalid caller fields")
        principal, lane = row["principal"], row["lane"]
        granted = row["scopes"]
        if (
            lane not in ROLES
            or not isinstance(principal, str)
            or not principal.strip()
            or not isinstance(row["tenant"], str)
            or not row["tenant"].strip()
            or (principal, lane) in seen
            or principal != ROLES[lane] + "_SVC"
            or not isinstance(granted, list)
            or not granted
            or not set(granted) <= SCOPES
            or len(granted) != len(set(granted))
            or _expires(row["expires"]) > end
        ):
            raise PermissionError("caller scope, identity or validity")
        if set(granted) != SCOPES:
            raise PermissionError("incomplete service scope")
        scopes.update(granted)
        seen.add((principal, lane))
    if {lane for _, lane in seen} != set(ROLES) or len(
        {c["tenant"] for c in config["callers"]}
    ) != 1:
        raise PermissionError("missing caller lane")
    return dict(
        scopes=sorted(scopes),
        revoked=sorted(set(revoked)),
        callers=digest(config["callers"]),
    )


def prepare(manifest, graph, expected, directory, config, authorities):
    approved = caller_policy(config, graph["review_expires"])
    external = config["external"]
    if (
        set(external)
        != {
            "resource",
            "issuer",
            "provider_policy",
            "deployment",
            "tools",
            "credential_binding",
        }
        or not all(re.fullmatch(HEX, v) for v in external.values())
        or external["tools"] != digest([schema(k, v[0]) for k, v in TOOLS.items()])
        or external["resource"] != digest(resource())
        or external["issuer"] != digest(resource().removesuffix("/mcp"))
    ):
        raise PermissionError("external binding or tool contract")
    artifacts = Path(directory) / "rendered" / "knowledge"
    ontology = read(artifacts / "ontology.json")
    capabilities = read(artifacts / "capabilities.json")
    cfg = dict(
        **builds(),
        policy=digest(approved),
        capabilities=digest(capabilities),
        ontology=digest(ontology),
        review=graph["review_digest"],
        model=config["model"],
        external=digest(external),
        build_commit=manifest["commit"],
        paths=config["paths"],
        candidate_archive=digest(manifest),
    )
    expected = dict(expected, runtime=cfg)
    runtime(graph, expected)
    return dict(
        candidate=manifest,
        graph=graph,
        expected=expected,
        policy=approved,
        capabilities=capabilities,
        ontology=ontology,
        external=external,
        harness_policy=policy(cfg, authorities),
    )


def proposal(envelope, account, authorities, manifest, graph):
    body = signed(envelope, authorities["owner"], "inventory-proposal", account)
    expected = body["expected"]
    cfg = runtime(graph, expected)
    if (
        manifest != body["candidate"]
        or graph != body["graph"]
        or digest(graph) != expected["graph"]
        or cfg["candidate_archive"] != digest(manifest)
        or cfg["build_commit"] != manifest["commit"]
        or any(cfg[k] != v for k, v in builds().items())
        or any(
            cfg[k] != digest(body[k])
            for k in ("capabilities", "ontology", "policy", "external")
        )
        or body["harness_policy"] != policy(cfg, authorities)
    ):
        raise PermissionError("owner proposal drift")
    return body


def bound(body, observed):
    if (
        not body["expected"]["queries"]
        or not observed["queries"]
        or set(body["expected"]["queries"].values()) & set(observed["queries"].values())
    ):
        raise PermissionError("replayed observation")
    result = evidence.definition(body["graph"], observed, body["expected"])
    return dict(body, seal=digest(result))


def verify_pair(proposed, validated, account, authorities, manifest, graph):
    body = proposal(proposed, account, authorities, manifest, graph)
    proof = signed(validated, authorities["validator"], "readback", account)
    ready = bound(body, proof["observed"])
    if (
        proof["proposal"] != digest(proposed)
        or proof["inventory"] != digest(ready)
        or proof["seal"] != ready["seal"]
        or datetime.fromisoformat(validated["body"]["issued"])
        < datetime.fromisoformat(proposed["body"]["issued"])
        or validated["body"]["expires"] != proposed["body"]["expires"]
    ):
        raise PermissionError("unrelated or stale observations")
    return ready, proof["observed"]


def _store(path, value):
    from ai.control_plane.trust import atomic

    atomic(path, value)


def publish(directory, ready, validated, key, account, authorities):
    """Append-only. Recover a partial pair only from the same signed observation."""
    seal = ready["seal"]
    root = Path(directory).resolve(strict=True)
    if not re.fullmatch(HEX, seal) or root.is_relative_to(ROOT.parent):
        raise PermissionError("protected inventory directory")
    folder = root / seal
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.resolve().parent != root:
        raise PermissionError("invalid destination")
    destination = folder / "validator.json"
    if not destination.exists():
        _store(destination, validated)
    if read(destination) != validated:
        raise PermissionError("observation collision")
    destination = folder / "owner.json"
    if not destination.exists():
        _store(
            destination,
            _sign(key, "inventory", account, validated["body"]["expires"], ready),
        )
    replay = AttestedReader(
        root, authorities["owner"], authorities["validator"], account
    )
    owner, observed = replay.load(seal)
    if (
        ready != owner
        or bound({k: v for k, v in owner.items() if k != "seal"}, observed) != owner
    ):
        raise PermissionError("published inventory mismatch")


def _authorize(run, ready, config, mode):
    """Persist the exact signed owner dispatch. A separate promoter cannot substitute targets."""
    from ops.lifecycle import load, pending

    dispatch_data = load(mode)
    envelope, account, plan, _, _, _ = dispatch_data
    if (
        pending(dispatch_data)[0]
        != {"promote": "seal", "rollback": "select", "renew": "renew"}[mode]
    ):
        raise PermissionError("incomplete custody chain")
    graph = ready["graph"]
    seal = ready["seal"]
    if (
        plan["release"] != graph["release"]
        or plan["sha"] != graph["commit"]
        or digest(ready["candidate"]) != plan["evidence"]["artifact"]
        or mode != "promote"
        and plan["target"] != seal
        or ready["harness_policy"] != policy(ready["expected"]["runtime"], roots())
    ):
        raise PermissionError("unauthorized release")
    dispatch = digest(envelope)
    plane = evidence.PLANE
    cfg = ready["expected"]["runtime"]
    if mode != "rollback":

        def revisions():
            return run.sql(
                "select revision,harness_hash,control_hash,serving_hash,build_commit,previous_hash,dispatch_hash,expires_at from "
                + plane
                + "HARNESS_POLICY where release_digest=%s order by revision",
                params=(seal,),
            ).fetchall()

        rows = revisions()
        prior = None
        revision = 1
        if mode == "renew":
            history = run.sql(
                "select revision,evidence_hash,expires_at from "
                + plane
                + "VALIDATED_IDS where digest=%s order by revision",
                params=(seal,),
            ).fetchall()
            if (
                not history
                or [r[0] for r in history] != list(range(1, len(history) + 1))
                or history[-1][2] > _now()
                or history[-1][1] != plan["previous_evidence"]
            ):
                raise PermissionError("renewal requires the expired head")
            prior = history[-1][1]
            revision = len(history) + 1
        fields = (
            revision,
            ready["harness_policy"],
            cfg["control"],
            cfg["serving"],
            graph["commit"],
            prior,
            dispatch,
        )
        if len(rows) == revision - 1:
            run.sql(
                "insert into "
                + plane
                + "HARNESS_POLICY(release_digest,revision,harness_hash,control_hash,serving_hash,build_commit,previous_hash,dispatch_hash,expires_at) select %s,%s,%s,%s,%s,%s,%s,%s,to_timestamp_tz(%s)",
                params=(seal, *fields, config["expires"]),
            )
            rows = revisions()
        if (
            len(rows) != revision
            or rows[-1][:-1] != fields
            or rows[-1][-1] != _expires(config["expires"])
        ):
            raise PermissionError("policy revision conflict")
    if mode == "renew":
        return
    previous = plan["prior"] or {}
    fields = (
        plan["operation"],
        "ROLLBACK" if mode == "rollback" else "PREPARE",
        previous.get("release"),
        previous.get("digest"),
        graph["release"],
        seal,
        dispatch,
    )
    expires = min(_expires(envelope["body"]["expires"]), _expires(config["expires"]))

    def saved():
        return run.sql(
            "select operation_id,action_name,expected_prior,prior_digest,requested,request_digest,dispatch_hash,expires_at from "
            + plane
            + "ROUTE_AUTHORIZATIONS where operation_id=%s",
            params=fields[:1],
        ).fetchall()

    if not saved():
        run.sql(
            "insert into "
            + plane
            + "ROUTE_AUTHORIZATIONS select %s,%s,%s,%s,%s,%s,%s,to_timestamp_tz(%s)",
            params=(*fields, expires.isoformat()),
        )
    if saved() != [(*fields, expires)]:
        raise PermissionError("conflicting route authority")


def install(run, ready, observed, config, account):
    """Atomic policy activation for validation. Active routes still require promotion."""
    evidence._owner(run, "RELEASE_OWNER")
    plane = evidence.PLANE
    graph = ready["graph"]
    if caller_policy(config, graph["review_expires"]) != ready["policy"]:
        raise PermissionError("unexpected caller configuration")
    caller_hash = digest(ready["policy"])
    release = ready["seal"]
    run.sql("begin")
    try:
        from ai.release.bronze import register

        register(run, graph, ready["expected"], observed)
        _authorize(run, ready, config, "promote")
        item = evidence.definition(graph, observed, ready["expected"])
        invalid = {
            row[0]
            for row in run.sql(
                "select object_hash from " + plane + "CURRENT_REVOCATIONS"
            ).fetchall()
        }
        if invalid & {release, item["source"], item["corpus"], *item["dependencies"]}:
            raise PermissionError("revoked dependency")
        if evidence.seal(run, graph, observed, ready["expected"]) != release:
            raise PermissionError("wrong seal")
        if run.sql(
            "select digest from " + plane + "CANDIDATE_RELEASE where release_id=%s",
            params=(graph["release"],),
        ).fetchall() != [(release,)]:
            raise PermissionError("candidate policy readback")
        existing = run.sql(
            "select count(*) from " + plane + "CALLER_POLICY where release_digest=%s",
            params=(release,),
        ).fetchone()[0]
        # A validator has one prequalification target. Keep previous consumer grants
        # and validated release rows untouched for whole-graph rollback.
        run.sql(
            "update " + plane + "CALLER_POLICY set expires_at=current_timestamp() "
            "where account_locator=%s and principal='OILGAS_VALIDATOR_SVC' "
            "and lane='validation' and expires_at>current_timestamp() and release_digest<>%s",
            params=(account, release),
        )
        entries = []
        for row in config["callers"]:
            lane = row["lane"]
            for scope in row["scopes"]:
                values = (
                    account,
                    row["principal"],
                    ROLES[lane],
                    row["tenant"],
                    scope,
                    lane,
                    release,
                    caller_hash,
                )
                if not existing:
                    run.sql(
                        "insert into " + plane + "CALLER_POLICY "
                        "select %s,%s,%s,%s,%s,%s,%s,%s,to_timestamp_tz(%s)",
                        params=(*values, row["expires"]),
                    )
                entries.append((*values, _expires(row["expires"])))
        stored = run.sql(
            "select account_locator,principal,role_name,tenant_id,scope_name,lane,release_digest,policy_hash,expires_at "
            "from "
            + plane
            + "CALLER_POLICY where release_digest=%s and expires_at>current_timestamp()",
            params=(release,),
        ).fetchall()
        if sorted(stored) != sorted(entries):
            raise PermissionError("policy readback")
        run.sql("commit")
    except Exception:
        run.sql("rollback")
        raise


def select_validation(run, ready, config, account, *, mode=None):
    """Move only the validation lane. Never grant beyond the signed interval."""
    evidence._owner(run, "RELEASE_OWNER")
    graph, seal = ready["graph"], ready["seal"]
    if caller_policy(config, graph["review_expires"]) != ready["policy"]:
        raise PermissionError("changed policy")
    (validator,) = [row for row in config["callers"] if row["lane"] == "validation"]
    policy_hash = digest(ready["policy"])
    rows = sorted(
        (validator["tenant"], scope, policy_hash, seal) for scope in validator["scopes"]
    )
    plane = evidence.PLANE
    lane = (
        "account_locator=%s and principal='OILGAS_VALIDATOR_SVC' "
        "and role_name='OILGAS_VALIDATOR' and lane='validation'"
    )
    select = (
        "select tenant_id,scope_name,policy_hash,release_digest from "
        + plane
        + "CALLER_POLICY where "
        + lane
    )
    run.sql("begin")
    try:
        if mode:
            _authorize(run, ready, config, mode)
        view = "CANDIDATE_RELEASE" if mode == "renew" else "ELIGIBLE_RELEASE"
        if run.sql(
            "select digest from " + plane + view + " where release_id=%s",
            params=(graph["release"],),
        ).fetchall() != [(seal,)]:
            raise PermissionError("ineligible validation target")
        if (
            sorted(
                run.sql(
                    select + " and release_digest=%s", params=(account, seal)
                ).fetchall()
            )
            != rows
        ):
            raise PermissionError("missing, duplicated or changed validation slot")
        run.sql(
            "update "
            + plane
            + "CALLER_POLICY set expires_at=current_timestamp() where "
            + lane
            + " and expires_at>current_timestamp() and release_digest<>%s",
            params=(account, seal),
        )
        run.sql(
            "update "
            + plane
            + "CALLER_POLICY set expires_at=to_timestamp_tz(%s) where "
            + lane
            + " and release_digest=%s and policy_hash=%s",
            params=(validator["expires"], account, seal, policy_hash),
        )
        if (
            sorted(
                run.sql(
                    select + " and expires_at>current_timestamp()", params=(account,)
                ).fetchall()
            )
            != rows
        ):
            raise PermissionError("validation slot conflict")
        run.sql("commit")
    except Exception:
        run.sql("rollback")
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("dbt", type=Path)
    parser.add_argument(
        "action", choices=["prepare", "observe", "seal", "check", "select", "renew"]
    )
    parser.add_argument("--target")
    for option in ("config", "proposal", "observation", "local"):
        parser.add_argument("--" + option, type=Path)
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    selection = args.action in {"select", "renew"}
    if (
        bool(args.config) != (args.action in ("prepare", "seal", "select", "renew"))
        or bool(args.proposal) == selection
        or bool(args.target) != selection
        or bool(args.local) != (args.action == "observe")
        or bool(args.observation) != (args.action not in ("prepare", "select", "renew"))
    ):
        parser.error(
            "owner needs --config, observe needs --local, select requires --target instead of proof files"
        )
    account = os.environ["OILGAS_LOCATOR"]
    authorities = roots()
    manifest, graph, _ = verify(args.directory, args.dbt)
    op = "inventory-" + graph["release"] + "-" + args.action
    if selection:
        reader = AttestedReader(
            os.environ["OILGAS_INVENTORIES"],
            authorities["owner"],
            authorities["validator"],
            account,
        )
        ready, observed = reader.load(args.target)
        config = read(args.config)
        original = read(reader.directory / args.target / "owner.json")
        if config["expires"] != original["body"]["expires"] or ready != bound(
            prepare(
                manifest, graph, ready["expected"], args.directory, config, authorities
            ),
            observed,
        ):
            raise PermissionError("original signed contract required")
        with reader_session("owner", op, manifest, args.attempt) as (run, hold):
            hold.check()
            select_validation(
                run,
                ready,
                config,
                account,
                mode="rollback" if args.action == "select" else "renew",
            )
        print(json.dumps(dict(action=args.action, seal=args.target)))
        return
    if args.action == "prepare":
        key = _key("owner", authorities)
        config = read(args.config)
        if args.proposal.exists():
            envelope = read(args.proposal)
            body = proposal(envelope, account, authorities, manifest, graph)
            if (
                body
                != prepare(
                    manifest,
                    graph,
                    body["expected"],
                    args.directory,
                    config,
                    authorities,
                )
                or config["expires"] != envelope["body"]["expires"]
            ):
                raise PermissionError("changed proposal")
            print(json.dumps(dict(proposal=digest(envelope))))
            return
        with reader_session("owner", op, manifest, args.attempt) as (run, hold):
            snapshot = baseline(run, args.directory, args.dbt, hold)
            body = prepare(
                manifest, graph, snapshot, args.directory, config, authorities
            )
        envelope = _sign(key, "inventory-proposal", account, config["expires"], body)
        _store(args.proposal, envelope)
        print(json.dumps(dict(proposal=digest(envelope))))
        return
    proposed = read(args.proposal)
    body = proposal(proposed, account, authorities, manifest, graph)
    if args.action == "observe":
        import duckdb

        key = _key("validator", authorities)
        if args.observation.exists():
            ready, _ = verify_pair(
                proposed, read(args.observation), account, authorities, manifest, graph
            )
            print(json.dumps(dict(action=args.action, seal=ready["seal"])))
            return
        with (
            reader_session("validator", op, manifest, args.attempt) as (run, hold),
            duckdb.connect(str(args.local), read_only=True) as local,
        ):
            observed = observe(
                run, args.directory, args.dbt, local, body["expected"], hold
            )
        ready = bound(body, observed)
        proof = dict(
            seal=ready["seal"],
            inventory=digest(ready),
            observed=observed,
            proposal=digest(proposed),
        )
        _store(
            args.observation,
            _sign(key, "readback", account, proposed["body"]["expires"], proof),
        )
    else:
        validated = read(args.observation)
        ready, observed = verify_pair(
            proposed, validated, account, authorities, manifest, graph
        )
        if args.action == "seal":
            key = _key("owner", authorities)
            config = read(args.config)
            if (
                config["expires"] != proposed["body"]["expires"]
                or prepare(
                    manifest,
                    graph,
                    body["expected"],
                    args.directory,
                    config,
                    authorities,
                )
                != body
            ):
                raise PermissionError("changed configuration")
            publish(
                os.environ["OILGAS_INVENTORIES"],
                ready,
                validated,
                key,
                account,
                authorities,
            )
            with reader_session("owner", op, manifest, args.attempt) as (run, hold):
                hold.check()
                install(run, ready, observed, config, account)
    print(json.dumps(dict(action=args.action, seal=ready["seal"])))


if __name__ == "__main__":
    main()
