"""Isolated validator. Replay the frozen primary matrix through the actual portal.

No sample policy, credential or case file is accepted from the release package.
This command never signs results or promotes. Failures persist for review.
"""

import argparse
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


def stage(root, job, case, prior, port, scope):
    """Write ahead. A lost response requires reconciliation, never a silent rerun."""
    name = digest([scope, job])
    result = root / (name + ".receipt")
    if result.exists():
        saved = read(result)
        check(saved["job"] == name and saved["scope"] == scope, "wrong result")
        return saved
    key = uuid4().hex
    req = {"question": case["question"]}
    if prior:
        req.update(conversation=prior["conversation"], revision=prior["revision"])
    token = (
        private(
            "RESTRICTED_TOKEN_FILE"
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


def evaluate(saved, case, ref, cases, cfg, events, key, exceptions):
    from ai.evals.serving import score, verify_exception

    cid = saved["correlation"]
    if saved["code"] != 200 or cid in exceptions:
        exception = exceptions.get(cid)
        if not exception:
            return {"score": "NOT_EVALUATED"}, None, None
        check(
            exception["correlation"] == cid
            and exception["http"] == saved["code"]
            and exception["response"] == saved["reply"],
            "unbound rejection",
        )
        return (
            verify_exception(case, exception, dict(ref, request_id=cid), cases),
            exception["request_id"],
            exception,
        )
    event = event_at(events, cid, key)
    result = event["result"]
    trace = event["trace"]
    check(
        (
            trace["correlation"],
            trace["seal"],
            trace["id"],
            trace["engine"],
            trace["harness"],
            trace["control"],
            trace["serving"],
            event["role"],
        )
        == (
            cid,
            ref["manifest"],
            saved["request"],
            result["request"],
            ref["harness"],
            cfg["control"],
            cfg["serving"],
            ref["role"],
        )
        and trace["evidence"] == saved["output"] == digest(present(result, cfg))
        and trace["receipt"] == digest(result["receipts"])
        and trace["reservations"]
        and trace["status"] == result["status"],
        "detached evidence",
    )
    return score(case, result, ref, cases), result["request"], trace


def campaign(args, owner, item):
    cases, suites = catalog()
    jobs = frozen(private("PRIMARY_MATRIX"), "primary")
    check(
        len(jobs) == len(cases) == 60
        and all(c.get("question") for c in cases.values()),
        "protected cases",
    )
    if args.suite == "smoke":
        jobs = [j for j in jobs if j["case"] in suites["post_promote"]]
    check(
        args.lane == "validation" or args.suite == "smoke", "only smoke on active route"
    )
    scope = dict(
        seal=digest(item),
        release=item["release"],
        lane=args.lane,
        suite=args.suite,
        operation=args.operation,
    )
    root = private("CAMPAIGN_STATE") / digest(scope)
    root.mkdir(exist_ok=True, mode=0o700)
    cfg = item["runtime"]
    records = {}
    proofs = {}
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
            )
        print("Portal receipts recorded", len(records), "No scoring performed")
        return
    e = os.environ
    bindings = signed(
        read(private("REFERENCE_LABELS")),
        e["OILGAS_VALIDATOR_PUBLIC"],
        "reference-labels",
        e["OILGAS_LOCATOR"],
    )
    check(
        bindings["scope"] == scope and bindings["catalog"] == digest(cases),
        "labels scope",
    )
    events = private("PRIVATE_STATE") / args.lane
    key = private("SESSION_KEY_FILE").read_bytes()
    exceptions = {}
    if "OILGAS_EXCEPTIONS" in e:
        special = signed(
            read(private("EXCEPTIONS")),
            e["OILGAS_VALIDATOR_PUBLIC"],
            "observed-exceptions",
            e["OILGAS_LOCATOR"],
        )
        check(special["scope"] == scope, "exceptions scope")
        exceptions = special["records"]
    oracle = root / "truth.json"
    if not oracle.exists():
        with reader_session(
            "validator", "oracle-" + digest(scope), owner["candidate"], args.attempt
        ) as (run, hold):
            hold.check()
            truth, queries = references(run, Target("PROD", scope["release"]))
            hold.check()
            put(oracle, dict(scope=scope, truth=truth, queries=queries))
    truth = read(oracle)
    check(truth["scope"] == scope, "wrong reference")
    counts = Counter()
    for job in jobs:
        k = job["case"]
        name = digest([scope, job])
        saved = read(root / (name + ".receipt"))
        check(saved["scope"] == scope and saved["job"] == name, "cross-scope")
        prior = proofs[job["prior"]]["request_id"] if job["prior"] else None
        identity = bindings["roles"][job["role"]]
        ref = dict(
            manifest=scope["seal"],
            release=item["release"],
            data=item["source"],
            corpus=item["corpus"],
            versions=owner["expected"]["versions"],
            model=cfg["model"],
            harness=cfg["harness"],
            lane=args.lane,
            prior=prior,
            truth=truth["truth"],
            queries=truth["queries"],
            role=identity["role"],
            principal=identity["principal"],
            labels=bindings["labels"].get(k, []),
        )
        verdict, request, trace = evaluate(
            saved, cases[k], ref, cases, cfg, events, key, exceptions
        )
        counts[verdict["score"]] += 1
        proofs[k] = dict(
            case=k,
            role=job["role"],
            operation=args.operation,
            lane=args.lane,
            request_id=request,
            prior=prior,
            manifest=scope["seal"],
            harness=cfg["harness"],
            score=verdict["score"],
            status=cases[k]["status"] if verdict["score"] == "PASS" else "UNVERIFIED",
            evidence=digest([saved, verdict]),
            observed=saved["reply"],
            trace=digest(trace),
            reference=digest(ref),
            identity=digest(identity),
        )
    if args.suite == "smoke":
        validate_smoke(args.operation, scope["seal"], proofs)
    dest = root / ("scores-" + digest(proofs) + ".json")
    if not dest.exists():
        put(dest, proofs)
    print("Scored", dict(counts), "private evidence", digest(proofs))
    check(
        counts == {"PASS": len(jobs)}
        and len({p["request_id"] for p in proofs.values()}) == len(jobs),
        "incomplete qualification",
    )

    dest = private(
        "PRIMARY_PROOFS"
        if args.suite == "primary"
        else "PRE_SMOKE"
        if args.lane == "validation"
        else "POST_SMOKE"
    )
    if not dest.exists():
        put(dest, proofs)
    check(read(dest) == proofs, "protected output collision")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "score", "verify", "attest"])
    p.add_argument("seal")
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--suite", choices=["primary", "smoke"], default="primary")
    p.add_argument("--lane", choices=["active", "validation"], default="validation")
    p.add_argument("--operation", default="primary")
    p.add_argument("--attempt", type=int, default=1)
    args = p.parse_args()
    check(
        re.fullmatch("[A-Za-z0-9_-]{1,64}", args.operation)
        and (args.suite != "primary" or args.operation == "primary"),
        "operation",
    )
    owner, observed, item = inventory(args.seal)
    if args.action in {"run", "score"}:
        return campaign(args, owner, item)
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
