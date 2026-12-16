"""Separated custody of blind cases, real validation portal calls and encrypted validator readback.

OILGAS_BLIND_CASES and BLIND_STATE remain custodian-only. Only private signed
commitments, request tickets and an encrypted observation cross the role boundary.
No decrypted questions, truth or event details are logged.
"""

import argparse
import base64
from datetime import datetime, timezone
import os
import secrets

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from ai.ci.semantic import Target
from ai.control_plane.broker import policy
from ai.control_plane.inventory import _key, _sign, roots
from ai.control_plane.qualification import (
    BLIND_RISKS,
    check,
    identifier,
    instant,
    scope_for,
    supplement,
)
from ai.control_plane.trust import atomic, AttestedReader, decode, read, signed
from ai.release.handoff import _aead
from ai.release.snapshot import canonical, digest
from ai.release.verify import reader_session
from ai.evals.runtime import catalog, references
from ai.evals.readback import independent, adverse, expected_ids
from ai.evals.serving import score
from ops import protected as runner
from ops.protected import private


def now():
    return datetime.now(timezone.utc).isoformat()


def commitment(samples, scope, public, nonce, known):
    risks = set()
    prior: dict[str, dict] = {}
    hashes: set[str] = set()
    gold = []
    risk_map = []
    for entry in samples:
        check(set(entry) == {"case", "actor", "risk", "labels", "truth"}, "case format")
        case = entry["case"]
        name = case["id"]
        risk = entry["risk"]
        actor = entry["actor"]
        question = case["question"]
        key = digest(question)
        tools = set(case["require"])
        check(
            isinstance(question, str)
            and question.strip()
            and name
            and name not in prior
            and key not in known | hashes
            and case["role"] in {"consumer", "restricted"}
            and risk in BLIND_RISKS
            and (not case.get("prior") or prior.get(case["prior"]) == actor)
            and not tools.intersection(case["forbid"])
            and (bool(case["ref"]) == bool(entry["truth"])),
            "unreviewed, repeated or out-of-order blind case",
        )
        conditions = {
            "routing": bool(case["routes"]) and bool(tools) and case["status"] == "OK",
            "numerical": bool(case["ref"]) and case["status"] == "OK",
            "documents": "search" in tools
            and bool(entry["labels"])
            and case["status"] == "OK",
            "bridge": "bridge" in tools and case["status"] == "OK",
            "access": "deny" in tools
            and case["role"] == "restricted"
            and case["status"] == "DENIED",
            "session": bool(case.get("prior")) and "session" in tools,
            "connector": "connector" in tools and case["status"] in {"OK", "TIMEOUT"},
        }
        check(conditions[risk], "misclassified blind risk")
        prior[name] = actor
        hashes.add(key)
        risks.add(risk)
        gold.append([key, digest(entry)])
        risk_map.append([key, risk])
    check(risks == BLIND_RISKS, "incomplete blind risk coverage")
    return dict(
        protocol="blind-v3",
        case_root=digest(sorted(hashes)),
        gold_root=digest(sorted(gold)),
        risk_root=digest(sorted(risk_map)),
        scope=scope,
        corpus=scope["corpus"],
        custodian=digest(public),
        nonce=nonce,
        count=len(samples),
    )


def _store(path, signer, kind, account, expiry, payload):
    if not path.exists():
        atomic(path, _sign(signer, kind, account, expiry, payload))
    stored = read(path)
    check(
        signed(stored, signer.public_key().public_bytes_raw().hex(), kind, account)
        == payload,
        "receipt mismatch",
    )
    return stored


def _job(entry, rules):
    case = entry["case"]
    job = dict(case=case["id"], role=case["role"], prior=case.get("prior"))
    actor = runner._actor(
        dict(roles={job["role"]: entry["actor"]}), job, rules, "validation"
    )
    return job, actor


def _secret(state, *, create=False):
    path = state / "recipient.bin"
    if create and not path.exists():
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as out:
            out.write(X25519PrivateKey.generate().private_bytes_raw())
            out.flush()
            os.fsync(out.fileno())
    check(not path.is_symlink(), "recipient key")
    return X25519PrivateKey.from_private_bytes(path.read_bytes())


def encrypt(payload, tickets, public):
    ephemeral = X25519PrivateKey.generate()
    aad = bytes.fromhex(digest(tickets))
    iv = os.urandom(12)
    encrypted = _aead(ephemeral, public, aad).encrypt(iv, canonical(payload), aad)
    return base64.b64encode(
        ephemeral.public_key().public_bytes_raw() + iv + encrypted
    ).decode("ascii")


def decrypt(cipher, tickets, key):
    packet = base64.b64decode(cipher, validate=True)
    aad = bytes.fromhex(digest(tickets))
    return decode(_aead(key, packet[:32], aad).decrypt(packet[32:44], packet[44:], aad))


def observe(requests, tickets, owner, observed, rules, scope, account, attempt):
    """The validator never receives the hidden text, gold labels or blind key."""
    authority = roots()
    signer = _key("validator", authority)
    expiry = tickets["body"]["expires"]
    output = private("BLIND_OBSERVATIONS")
    if output.exists():
        payload = signed(
            read(output), authority["validator"], "blind-observations", account
        )
        check(payload["tickets"] == digest(tickets), "different observation")
        return
    session_key = private("SESSION_KEY_FILE").read_bytes()
    results = {}
    with reader_session(
        "validator", "blind-" + digest(tickets), owner["candidate"], attempt
    ) as (run, hold):
        run.sql("alter session set use_cached_result=false")
        truth, queries = references(run, Target("PROD", scope["release"]))
        for row in requests["tickets"]:
            hold.check()
            cid = row["correlation"]
            event = runner.event_at(
                private("PRIVATE_STATE") / "validation", cid, session_key
            )
            trace = event["trace"]
            check(
                cid not in results
                and trace["correlation"] == cid
                and trace["input"] == row["input"]
                and trace["seal"] == scope["seal"]
                and trace["lane"] == "validation"
                and instant(requests["started"])
                <= instant(trace["started"])
                <= instant(trace["completed"])
                <= instant(tickets["body"]["issued"]),
                "unrelated validation ticket",
            )
            access = runner._manifest(
                owner, observed, scope, rules, row["actor"], account
            )
            proof = independent(
                run, event, access, owner["graph"]["config"]["as_of"], hold
            )
            results[cid] = dict(event=event, proof=proof)
    exceptions = {}
    if any(r["event"]["trace"]["status"] == "TIMEOUT" for r in results.values()):
        report, _ = runner._attested(private("BLIND_EXCEPTIONS"), "observed-exceptions")
        check(report["scope"] == scope, "foreign timeout")
        exceptions = report["records"]
    material = dict(
        results=results, truth=truth, queries=queries, exceptions=exceptions
    )
    cipher = encrypt(material, tickets, bytes.fromhex(requests["recipient"]))
    _store(
        output,
        signer,
        "blind-observations",
        account,
        expiry,
        dict(tickets=digest(tickets), cipher=cipher),
    )


def evaluate(samples, root, scope, requests, material, context, observation):
    owner, observed, item, account, rules = context
    cfg = item["runtime"]
    seen: set[str] = set()
    cases = {x["case"]["id"]: x["case"] for x in samples}
    records: dict[str, dict] = {}
    identities: dict[str, str] = {}
    executions = []
    check(
        {t["correlation"] for t in requests["tickets"]} == set(material["results"]),
        "observation coverage",
    )
    for entry, ticket in zip(samples, requests["tickets"], strict=True):
        case = entry["case"]
        job, actor = _job(entry, rules)
        parent = job["prior"]
        access = runner._manifest(owner, observed, scope, rules, actor, account)
        cid = ticket["correlation"]
        record = material["results"][cid]
        saved, event = runner._capture(
            scope,
            job,
            case,
            actor,
            root,
            records.get(parent),
            access,
            cfg,
            None,
            observed_event=record["event"],
        )
        result = event["result"]
        proof = record["proof"]
        req = result.get("request", cid)
        check(
            ticket["actor"] == actor
            and saved["correlation"] == cid
            and event["trace"]["input"] == ticket["input"]
            and proof["event"] == digest(event)
            and proof["ids"] == expected_ids(event)
            and set(proof["checks"]) == set(result["evidence"])
            and identifier(proof["query"])
            and not seen.intersection([req, cid, proof["query"], *proof["ids"]]),
            "blind replay or detached assertion",
        )
        seen.update([req, cid, proof["query"], *proof["ids"]])
        if parent:
            check(
                instant(records[parent]["completed"])
                <= instant(event["trace"]["started"]),
                "follow-up chronology",
            )
        if case["ref"]:
            check(
                entry["truth"] == material["truth"][case["ref"]],
                "blind oracle mismatch",
            )
        ref = dict(
            manifest=scope["seal"],
            release=scope["release"],
            data=item["source"],
            corpus=item["corpus"],
            versions=access["versions"],
            model=cfg["model"],
            harness=cfg["harness"],
            lane="validation",
            prior=identities.get(parent),
            truth=material["truth"],
            queries=material["queries"],
            role=access["role"],
            principal=digest(access["principal"]),
            labels=entry["labels"],
            access=access,
            resource=actor["resource"],
            as_of=owner["graph"]["config"]["as_of"],
        )
        verdict = (
            score(case, result, ref, cases)
            if saved["code"] == 200
            else adverse(
                case, saved, event, ref, material["exceptions"].get(cid), cases
            )
        )
        records[job["case"]] = dict(saved, completed=event["trace"]["completed"])
        identities[job["case"]] = req
        row = dict(
            request_id=req,
            case_hash=digest(case["question"]),
            reference=digest(entry),
            risk=entry["risk"],
            trace=digest(event["trace"]),
            observation=digest([digest(observation), proof, saved, verdict]),
            manifest=scope["seal"],
            harness=cfg["harness"],
            executed=event["trace"]["completed"],
        )
        executions.append(
            dict(row, evidence=digest(row), score=verdict["score"], lane="validation")
        )
    return executions


def run(args):
    role = "validator" if args.action == "observe" else "custodian"
    check(os.environ["OILGAS_ACTOR"] == role, "blind worker identity")
    public = roots()
    key = _key(role, public)
    account = os.environ["OILGAS_LOCATOR"]
    owner, observed, item = runner.inventory(args.seal)
    binding = scope_for(item)
    reader = AttestedReader(
        private("INVENTORIES"), public["owner"], public["validator"], account
    )
    rules = policy(reader, args.seal, "validation")
    path = private("BLIND_FREEZE")
    if role == "custodian":
        samples = read(private("BLIND_CASES"))
        known = {digest(c["question"]) for c in catalog()[0].values()}
        for entry in samples:
            _job(entry, rules)
        if args.action == "freeze" and not path.exists():
            committed = commitment(
                samples, binding, public["custodian"], secrets.token_hex(32), known
            )
            expiry = min(
                datetime.fromisoformat(read(p)["body"]["expires"])
                for p in (
                    private("BROKER_POLICY"),
                    private("INVENTORIES") / args.seal / "owner.json",
                )
            )
            if "OILGAS_BLIND_EXPIRES" in os.environ:
                expiry = min(
                    expiry, datetime.fromisoformat(os.environ["OILGAS_BLIND_EXPIRES"])
                )
            _store(path, key, "blind-freeze", account, expiry.isoformat(), committed)
    freeze = read(path)
    fixed = signed(freeze, public["custodian"], "blind-freeze", account)
    check(fixed["scope"] == binding, "foreign commitment")
    scope = dict(
        seal=args.seal,
        release=item["release"],
        lane="validation",
        suite="blind",
        operation=digest(freeze),
    )
    ticket_path = private("BLIND_TICKETS")
    expiry = freeze["body"]["expires"]
    if role == "custodian":
        check(
            commitment(samples, binding, public["custodian"], fixed["nonce"], known)
            == fixed,
            "blind gold or input drift",
        )
        root = private("BLIND_STATE") / digest(freeze)
        root.mkdir(mode=0o700, exist_ok=True)
        check(not root.is_symlink(), "custody path")
        if args.action == "freeze":
            return digest(freeze)
        if args.action == "run" and not ticket_path.exists():
            marker = root / "started.json"
            if not marker.exists():
                atomic(
                    marker,
                    _sign(
                        key, "blind-start", account, expiry, dict(freeze=digest(freeze))
                    ),
                )
            start = read(marker)
            check(
                signed(start, public["custodian"], "blind-start", account)
                == dict(freeze=digest(freeze)),
                "replayed campaign",
            )
            receipt = []
            records: dict[str, dict] = {}
            for entry in samples:
                job, actor = _job(entry, rules)
                prior = records.get(job["prior"])
                saved = runner.stage(
                    root, job, entry["case"], prior, args.port, scope, actor
                )
                records[job["case"]] = saved
                intent = read(root / (saved["job"] + ".start"))
                receipt.append(
                    dict(
                        correlation=saved["correlation"],
                        actor=actor,
                        input=intent["input"],
                    )
                )
            recipient = _secret(root, create=True).public_key().public_bytes_raw().hex()
            _store(
                ticket_path,
                key,
                "blind-tickets",
                account,
                expiry,
                dict(
                    freeze=digest(freeze),
                    tickets=receipt,
                    recipient=recipient,
                    started=start["body"]["issued"],
                ),
            )
    tickets = read(ticket_path)
    requests = signed(tickets, public["custodian"], "blind-tickets", account)
    check(
        requests["freeze"] == digest(freeze)
        and len(requests["tickets"]) == fixed["count"]
        and instant(freeze["body"]["issued"])
        < instant(requests["started"])
        <= instant(tickets["body"]["issued"]),
        "blind receipt chronology",
    )
    if args.action == "run":
        return digest(tickets)
    if role == "validator":
        observe(requests, tickets, owner, observed, rules, scope, account, args.attempt)
        return digest(read(private("BLIND_OBSERVATIONS")))
    envelope = read(private("BLIND_OBSERVATIONS"))
    verified = signed(envelope, public["validator"], "blind-observations", account)
    check(
        verified["tickets"] == digest(tickets)
        and instant(tickets["body"]["issued"]) <= instant(envelope["body"]["issued"]),
        "swapped observations",
    )
    evidence = decrypt(verified["cipher"], tickets, _secret(root))
    executions = evaluate(
        samples,
        root,
        scope,
        requests,
        evidence,
        (owner, observed, item, account, rules),
        envelope,
    )
    result = dict(
        freeze=digest(freeze),
        scope=binding,
        started=requests["started"],
        finished=envelope["body"]["issued"],
        executions=executions,
    )
    signed_result = _store(
        private("BLIND_RESULT"), key, "blind-result", account, expiry, result
    )
    return supplement(
        freeze,
        signed_result,
        public["custodian"],
        account,
        binding,
        set(),
        known,
        live=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["freeze", "run", "observe", "score"])
    parser.add_argument("seal")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    try:
        print(args.action, run(args))
    except Exception as error:
        raise SystemExit(
            "Blind evaluation withheld (" + type(error).__name__ + ")"
        ) from None


if __name__ == "__main__":
    main()
