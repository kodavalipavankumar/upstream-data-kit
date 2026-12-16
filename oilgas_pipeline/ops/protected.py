"""Isolated validator. Replay the frozen primary matrix through the actual portal.

No sample policy, credential or case file is accepted from the release package.
Only the isolated validator signs factual readbacks. No route changes. Failures persist for review.
"""

import argparse
from datetime import datetime, timezone
from types import SimpleNamespace
from ai.control_plane.broker import Delegate, SERVICES, PERSONAS, policy, RESOURCES
from ai.control_plane.inventory import _key, _sign, roots
from ai.control_plane.serve import Access, serving_manifest
from ai.evals.readback import adverse, independent, expected_ids
from ai.evals.serving import score
from collections import Counter
import hmac
import os
from pathlib import Path
import re
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import requests
from ai.ci.semantic import Target
from ai.control_plane.evidence import definition, attest, validate_smoke
from ai.control_plane.qualification import check, frozen, identifier, verify
from ai.control_plane.serve import present
from ai.control_plane.trust import read, signed, decode, AttestedReader, ROOT
from ai.evals.runtime import catalog, references
from ai.release.snapshot import digest, canonical
from ai.release.verify import reader_session
from ops.allowance import status


def private(name):
    p = Path(os.environ["OILGAS_" + name])
    check(
        p.is_absolute()
        and not p.is_symlink()
        and not p.resolve().is_relative_to(ROOT.parent),
        "protected storage",
    )
    return p


def inventory(seal):
    e = os.environ
    reader = AttestedReader(
        private("INVENTORIES"),
        e["OILGAS_OWNER_PUBLIC"],
        e["OILGAS_VALIDATOR_PUBLIC"],
        e["OILGAS_LOCATOR"],
    )
    owner, observed = reader.load(seal)
    item = definition(owner["graph"], observed, owner["expected"])
    check(seal == digest(item), "wrong inventory")
    return owner, observed, item


def put(path, data):
    with path.open("xb") as stream:
        stream.write(canonical(data))
        stream.flush()
        os.fsync(stream.fileno())


def event_at(directory, cid, key):
    check(re.fullmatch("[0-9a-f]{32}", cid), "correlation")
    path = directory / (cid + ".bin")
    check(
        not path.is_symlink() and path.stat().st_size <= 32 * 1024**2, "invalid capture"
    )
    raw = path.read_bytes()
    return decode(
        AESGCM(hmac.digest(key, b"audit/v1", "sha256")).decrypt(
            raw[:12], raw[12:], cid.encode()
        )
    )


def post(port, token, request, identity):
    check(1 <= port < 65536, "local portal")
    with requests.Session() as client:
        client.trust_env = False
        with client.post(
            "http://127.0.0.1:" + str(port) + "/v1/investigations",
            json=request,
            headers={"Idempotency-Key": identity, "Authorization": "Bearer " + token},
            allow_redirects=False,
            timeout=(3, 120),
            stream=True,
        ) as response:
            check(
                response.status_code in {200, 403, 504}
                and response.headers.get("Cache-Control") == "no-store",
                "portal request failed",
            )
            raw = response.raw.read(4 * 1024**2 + 1, decode_content=True)
            check(len(raw) <= 4 * 1024**2, "oversized response")
            receipt = decode(raw)
            check(re.fullmatch("[a-f0-9]{32}", receipt["correlation"]), "correlation")
            return response.status_code, receipt


def stage(root, job, case, prior, port, scope, actor=None):
    """Write ahead. A lost response requires reconciliation, never a silent rerun."""
    name = digest([scope, job])
    result = root / (name + ".receipt")
    if result.exists():
        saved = read(result)
        check(saved["job"] == name and saved["scope"] == scope, "wrong result")
        return saved
    key = uuid4().hex
    req = {"question": case["question"]}
    if actor and actor["resource"] != "investigation":
        req["resource"] = actor["resource"]
    if prior:
        req.update(conversation=prior["conversation"], revision=prior["revision"])
    token = (
        private(
            "DOCS_TOKEN_FILE"
            if actor and actor["persona"] == "documents"
            else "RESTRICTED_TOKEN_FILE"
            if job["role"] == "restricted"
            else "CALLER_TOKEN_FILE"
        )
        .read_text()
        .strip()
    )
    check(bool(token), "missing binding")
    put(root / (name + ".start"), dict(job=name, key=key, input=digest(req)))
    code, reply = post(port, token, req, key)
    saved = dict(
        scope=scope,
        job=name,
        code=code,
        correlation=reply["correlation"],
        reply=digest(reply),
    )
    if code == 200:
        presented = {k: reply[k] for k in ("status", "path", "evidence", "synthesis")}
        check(
            reply["release"] == scope["release"]
            and identifier(reply["request"])
            and set(reply)
            == set(presented)
            | {"request", "release", "conversation", "revision", "correlation"},
            "unbound result",
        )
        saved.update(
            output=digest(presented),
            conversation=reply["conversation"],
            revision=reply["revision"],
            request=reply["request"],
        )
    else:
        check(
            set(reply) == {"error", "correlation"}
            and reply["error"] == {403: "forbidden", 504: "timeout"}[code],
            "error disclosure",
        )
    put(result, saved)
    return saved


def _capture(
    scope, job, case, actor, root, prior, access, cfg, key, *, observed_event=None
):
    name = digest([scope, job])
    saved = read(root / (name + ".receipt"))
    start = read(root / (name + ".start"))
    request = {"question": case["question"]}
    if actor["resource"] != "investigation":
        request["resource"] = actor["resource"]
    if prior:
        request.update(conversation=prior["conversation"], revision=prior["revision"])
    cid = saved["correlation"]
    if (key is None) == (observed_event is None):
        raise PermissionError("exactly one authenticated event source required")
    event = (
        event_at(private("PRIVATE_STATE") / scope["lane"], cid, key)
        if key is not None
        else observed_event
    )
    trace = event["trace"]
    lane = scope["lane"]
    check(
        saved["scope"] == scope
        and saved["job"] == name == start["job"]
        and start["input"] == digest(request) == trace["input"]
        and trace["idempotency"] == digest(start["key"])
        and all(trace[k] == cfg[k] for k in ("model", "serving", "control", "harness"))
        and trace["lane"] == lane
        and trace["seal"] == scope["seal"]
        and trace["release"] == scope["release"]
        and trace["correlation"] == cid
        and trace["operation"] == (scope["operation"] if lane == "canary" else "")
        and trace["query_tag"] == "OILGAS_API_" + cid
        and trace["reservations"]
        and trace["environment"] == "PROD"
        and trace["account"] == access["account"]
        and event["role"] == access["role"]
        and event["principal"] == digest(access["principal"])
        and event["delegate"] == access["delegate"]
        and event["tenant"] == access["tenant"]
        and event["policy"] == access["delegated_policy"]
        and event["persona"] == actor["persona"]
        and event["actor"] == PERSONAS.get(actor["persona"], access["role"])
        and trace["authorization"]
        and trace["status"] == event["result"]["status"],
        "detached evidence",
    )
    result = event["result"]
    if saved["code"] == 200:
        out = present(result, cfg)
        check(
            trace["engine"] == result["request"]
            and trace["id"] == saved["request"]
            and trace["receipt"] == digest(result["receipts"])
            and trace["evidence"] == saved["output"] == digest(out)
            and trace["conversation"] == saved["conversation"]
            and trace["revision"] == saved["revision"]
            and trace["revision"] == 1 + (prior["revision"] if prior else 0)
            and (not prior or prior["conversation"] == trace["conversation"])
            and saved["reply"]
            == digest(
                dict(
                    out,
                    release=scope["release"],
                    conversation=trace["conversation"],
                    revision=trace["revision"],
                    request=trace["id"],
                    correlation=cid,
                )
            ),
            "public reply substitution",
        )
    else:
        check(
            saved["code"] in (403, 504)
            and saved["reply"]
            == digest(
                dict(
                    correlation=cid,
                    error={403: "forbidden", 504: "timeout"}[saved["code"]],
                )
            ),
            "unexpected error payload",
        )
    return saved, event


def _actor(bindings, job, rules, lane):
    k = job["case"]
    a = bindings.get("actors", {}).get(k, bindings["roles"].get(job["role"]))
    check(
        a
        and set(a) == {"subject", "tenant", "persona", "resource"}
        and a["resource"] in RESOURCES
        and (a["persona"] == "full") == (job["role"] == "consumer"),
        "wrong actor",
    )
    grant = rules["subjects"][a["subject"]]
    check(
        lane in grant["lanes"]
        and a["tenant"] == grant["tenant"]
        and a["persona"] == grant["persona"]
        and a["subject"] not in rules["revoked"],
        "wrong delegation",
    )
    return a


def _manifest(owner, observed, scope, rules, actor, account):
    role = SERVICES[scope["lane"]]
    target = Target("PROD", scope["release"])
    endpoint = (
        target.ai
        + ".MASTER_ORCHESTRATOR!"
        + observed["versions"]["MASTER_ORCHESTRATOR"]["version"]
    )
    identity = Access(
        account,
        role + "_SVC",
        role,
        actor["tenant"],
        tuple(sorted(owner["policy"]["scopes"])),
        digest(owner["policy"]),
        (scope["release"], scope["seal"], endpoint),
        scope["lane"],
    )
    delegate = Delegate(
        actor["subject"],
        actor["tenant"],
        actor["persona"],
        scope["lane"],
        digest(rules),
    )
    return serving_manifest(identity, owner, observed, delegate)


def _attested(path, kind):
    doc = read(path)
    return signed(
        doc, os.environ["OILGAS_VALIDATOR_PUBLIC"], kind, os.environ["OILGAS_LOCATOR"]
    ), datetime.fromisoformat(doc["body"]["issued"])


def _sign_truth(path, kind, payload):
    authorities = roots()
    key = _key("validator", authorities)
    limit = read(private("REFERENCE_LABELS"))["body"]["expires"]
    put(path, _sign(key, kind, os.environ["OILGAS_LOCATOR"], limit, payload))


def _run(args, owner, observed, item, *, offline=False):
    cases, suites = catalog()
    jobs = frozen(private("PRIMARY_MATRIX"), "primary")
    check(
        len(jobs) == len(cases) == 60
        and all(c.get("question") for c in cases.values())
        and {j["case"] for j in jobs} == set(cases),
        "frozen membership",
    )
    if args.suite == "smoke":
        jobs = [j for j in jobs if j["case"] in suites["post_promote"]]
    check(
        args.lane == "validation" or args.suite == "smoke",
        "only isolated full evaluations",
    )
    scope = dict(
        seal=digest(item),
        release=item["release"],
        lane=args.lane,
        suite=args.suite,
        operation=args.operation,
    )
    root = private("CAMPAIGN_STATE") / digest(scope)
    check(not root.is_symlink(), "private campaign directory")
    if not offline:
        root.mkdir(exist_ok=True, mode=0o700)
    account = os.environ["OILGAS_LOCATOR"]
    rules = policy(
        SimpleNamespace(
            account=account,
            owner=os.environ["OILGAS_OWNER_PUBLIC"],
            validator=os.environ["OILGAS_VALIDATOR_PUBLIC"],
        ),
        scope["seal"],
        args.lane,
    )
    binding, prepared = _attested(private("REFERENCE_LABELS"), "reference-labels")
    check(
        binding["scope"] == scope
        and binding["catalog"] == digest(cases)
        and binding["policy"] == digest(rules),
        "unrelated labels",
    )
    actors = {j["case"]: _actor(binding, j, rules, args.lane) for j in jobs}
    cfg = item["runtime"]
    records: dict = {}
    if args.action == "run":
        status()
        for job in jobs:
            k = job["case"]
            records[k] = stage(
                root,
                job,
                cases[k],
                records[job["prior"]] if job["prior"] else None,
                args.port,
                scope,
                actors[k],
            )
        print("Captured", len(records), "No scoring performed")
        return
    key = private("SESSION_KEY_FILE").read_bytes()
    labels = binding["labels"]
    exceptions = {}
    if "OILGAS_EXCEPTIONS" in os.environ and any(
        cases[j["case"]]["status"] == "TIMEOUT" for j in jobs
    ):
        observed_errors, _ = _attested(private("EXCEPTIONS"), "observed-exceptions")
        check(observed_errors["scope"] == scope, "wrong connector scope")
        exceptions = observed_errors["records"]
    oracle = root / "truth.json"
    target = Target("PROD", scope["release"])
    from contextlib import ExitStack

    stack = ExitStack()
    run = hold = None

    def reader():
        nonlocal run, hold
        if offline:
            raise PermissionError("missing independent readback")
        if run is None:
            run, hold = stack.enter_context(
                reader_session(
                    "validator",
                    "oracle-" + digest(scope),
                    owner["candidate"],
                    args.attempt,
                )
            )
            run.sql("alter session set use_cached_result=false")
        hold.check()
        return run

    counts: Counter[str] = Counter()
    proofs: dict = {}
    details: dict = {}
    seen: set[str] = set()
    with stack:
        if not oracle.exists():
            truth, queries = references(reader(), target)
            if hold is None:
                raise PermissionError("missing reference lease")
            hold.check()
            _sign_truth(
                oracle,
                "portal-truth",
                dict(scope=scope, truth=truth, queries=queries, catalog=digest(cases)),
            )
        facts, when = _attested(oracle, "portal-truth")
        check(
            facts["scope"] == scope
            and facts["catalog"] == digest(cases)
            and prepared <= when,
            "oracle identity",
        )
        for job in jobs:
            k = job["case"]
            case = cases[k]
            prior = job["prior"]
            if prior and (prior not in records or prior not in proofs):
                check(not offline, "missing prior capture")
                counts["NOT_EVALUATED"] += 1
                continue
            actor = actors[k]
            access = _manifest(owner, observed, scope, rules, actor, account)
            try:
                saved, event = _capture(
                    scope,
                    job,
                    case,
                    actor,
                    root,
                    records[prior] if prior else None,
                    access,
                    cfg,
                    key,
                )
            except FileNotFoundError:
                if offline:
                    raise
                counts["NOT_EVALUATED"] += 1
                continue
            records[k] = saved
            trace = event["trace"]
            cid = trace["correlation"]
            start = datetime.fromisoformat(trace["started"])
            end = datetime.fromisoformat(trace["completed"])
            check(
                prepared <= start <= end <= datetime.now(timezone.utc)
                and (
                    not prior
                    or datetime.fromisoformat(details[prior]["trace"]["completed"])
                    <= start
                ),
                "campaign chronology",
            )
            result = event["result"]
            request = result.get("request", cid)
            parent = proofs[prior]["request_id"] if prior else None
            check(
                identifier(request) and request not in seen and cid not in seen,
                "response reuse",
            )
            seen.update((request, cid))
            ref = dict(
                manifest=scope["seal"],
                release=item["release"],
                data=item["source"],
                corpus=item["corpus"],
                versions=access["versions"],
                model=cfg["model"],
                harness=cfg["harness"],
                lane=args.lane,
                prior=parent,
                truth=facts["truth"],
                queries=facts["queries"],
                role=access["role"],
                principal=digest(access["principal"]),
                labels=labels.get(k, []),
                access=access,
                resource=actor["resource"],
                as_of=owner["graph"]["config"]["as_of"],
            )
            verdict = (
                score(case, result, ref, cases)
                if saved["code"] == 200
                else adverse(case, saved, event, ref, exceptions.get(cid), cases)
            )
            lookup = root / (cid + ".observation")
            verified = None
            if verdict["score"] == "PASS":
                if not lookup.exists():
                    try:
                        report = independent(
                            reader(), event, access, ref["as_of"], hold
                        )
                        _sign_truth(
                            lookup,
                            "case-observation",
                            dict(report, case=k, scope=scope, correlation=cid),
                        )
                    except (
                        PermissionError,
                        ValueError,
                        KeyError,
                        IndexError,
                        TypeError,
                    ):
                        if offline:
                            raise
                        verdict = dict(
                            score="NOT_EVALUATED", checks={"independent": False}
                        )
                if lookup.exists():
                    verified, issued = _attested(lookup, "case-observation")
                    check(
                        verified["case"] == k
                        and verified["correlation"] == cid
                        and verified["scope"] == scope
                        and verified["event"] == digest(event)
                        and end <= issued
                        and verified["ids"] == expected_ids(event)
                        and set(verified["checks"]) == set(result["evidence"])
                        and identifier(verified["query"])
                        and not seen.intersection(
                            {verified["query"], *verified["ids"]}
                        ),
                        "unbound or reused observation",
                    )
                    seen.update([verified["query"], *verified["ids"]])
            counts[verdict["score"]] += 1
            proofs[k] = dict(
                case=k,
                role=job["role"],
                operation=args.operation,
                lane=args.lane,
                correlation=cid,
                request_id=request,
                prior=parent,
                manifest=scope["seal"],
                harness=cfg["harness"],
                score=verdict["score"],
                status=trace["status"],
                evidence=digest([saved, verdict, verified]),
                observed=saved["reply"],
                trace=digest(trace),
                reference=digest(ref),
                identity=digest(actor),
            )
            details[k] = dict(
                verdict=verdict,
                trace=trace,
                observed=saved["reply"],
                status=trace["status"],
                event=event,
                labels=ref["labels"],
            )
    if not offline:
        dest = root / ("scores-" + digest(proofs) + ".json")
        if not dest.exists():
            put(dest, proofs)
        print("Scored", dict(counts), "private evidence", digest(proofs))
    check(
        counts == {"PASS": len(jobs)} and len(proofs) == len(jobs),
        "incomplete qualification",
    )
    return proofs, details


def replay_primary(item, env=None):
    """Reopen all 60 raw encrypted records. No live connection, signer or replay request."""
    if env is not None:
        check(
            all(
                env.get("OILGAS_" + k) == os.environ.get("OILGAS_" + k)
                for k in (
                    "LOCATOR",
                    "OWNER_PUBLIC",
                    "VALIDATOR_PUBLIC",
                    "PRIMARY_MATRIX",
                    "CAMPAIGN_STATE",
                    "BROKER_POLICY",
                    "REFERENCE_LABELS",
                    "PRIVATE_STATE",
                    "SESSION_KEY_FILE",
                    "INVENTORIES",
                )
            ),
            "different trust environment",
        )
    owner, observed, sealed = inventory(digest(item))
    check(item == sealed, "unrelated primary inventory")
    return _run(
        SimpleNamespace(
            lane="validation", suite="primary", operation="primary", action="score"
        ),
        owner,
        observed,
        item,
        offline=True,
    )


def campaign(args, owner, observed, item):
    outcome = _run(args, owner, observed, item)
    if args.action == "run":
        return
    proofs, _ = outcome
    if args.suite == "smoke":
        validate_smoke(args.operation, digest(item), proofs)
    dest = private(
        "PRIMARY_PROOFS"
        if args.suite == "primary"
        else {
            "validation": "PRE_SMOKE",
            "canary": "POST_SMOKE",
            "active": "ACTIVE_SMOKE",
        }[args.lane]
    )
    if not dest.exists():
        put(dest, proofs)
    check(read(dest) == proofs, "protected output collision")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "score", "verify", "attest"])
    p.add_argument("seal")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--suite", choices=["primary", "smoke"], default="primary")
    p.add_argument(
        "--lane", choices=["active", "canary", "validation"], default="validation"
    )
    p.add_argument("--operation", default="primary")
    p.add_argument("--attempt", type=int, default=1)
    args = p.parse_args()
    check(
        re.fullmatch("[A-Za-z0-9_-]{1,64}", args.operation)
        and (args.suite != "primary" or args.operation == "primary"),
        "operation",
    )
    if args.port is None:
        args.port = {"active": 8080, "validation": 8081, "canary": 8082}[args.lane]
    owner, observed, item = inventory(args.seal)
    if args.action in {"run", "score"}:
        return campaign(args, owner, observed, item)
    proofs, bundle = read(private("PRIMARY_PROOFS")), read(private("QUALIFICATION"))
    policy = verify(item, proofs, bundle)
    if args.action == "attest":
        with reader_session(
            "validator", "attest-" + args.seal, owner["candidate"], args.attempt
        ) as (run, hold):
            hold.check()
            attest(
                run,
                owner["graph"],
                observed,
                owner["expected"],
                item["runtime"]["harness"],
                {k: p["score"] for k, p in proofs.items()},
                proofs,
                supplement=bundle,
            )
    print(args.action, "verified policy", policy)


if __name__ == "__main__":
    main()
