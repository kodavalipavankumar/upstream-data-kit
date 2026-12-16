"""Collect the frozen DEV comparisons in bounded, restartable windows.

Use check with OILGAS_COMPARISON_MATRIX. For run and replay also provide
--candidate (digest of the inspected DEV candidate), OILGAS_COMPARISON_BUNDLE,
OILGAS_CAMPAIGN_STATE, OILGAS_SESSION_KEY_FILE and the protected catalog.
Install uses the existing DEV experiment installer. Run verifies installed
arms, holds the shared trial allowance and stores encrypted, unscored events.
Replay additionally needs OILGAS_COMPARISON_PROOFS, a validator-signed
dev-comparison envelope containing manifest, matrix, catalog, labels, proofs
keyed by assignment digest and the digest of each independently observed event
in events. Offline scores never constitute another live execution.
"""

import argparse
import asyncio
from datetime import date
from collections import Counter
from contextlib import contextmanager, nullcontext
import hashlib
import hmac
import json
import os
from time import monotonic

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import yaml

from ai.ci.semantic import Target
from ai.control_plane.qualification import check, frozen
from ai.control_plane.trust import builds, decode, read, signed
from ai.evals import runtime
from ai.knowledge.authorization import for_manifest, future
from ai.knowledge.catalog import Resolver
from ai.orchestration.capabilities import build
from ai.orchestration.investigation import Investigation
from ai.release.snapshot import canonical, digest
from ops import allowance
from ops.campaign import grants, objects, serving, search_owner
from ops.experiments import BASE, ALTERNATIVE, variants, install
from ops.limits import warehouse
from ops.protected import private, put
from ops.runtime import principal
from ops.session import Run, session, sf
from ops.traces import read_child

ARMS = (*runtime.CONDITIONS, "ALT")


def assignments(path):
    jobs = frozen(path, "comparison")
    full = list(runtime.matrix())
    runtime.validate_matrix(full)
    ids = {
        j["case"] for j in full if j["experiment"] != "E5" or j["topology"] != "router"
    }
    check(
        len(jobs) == 104
        and Counter(map(digest, jobs))
        == Counter(digest(j) for j in full if j["case"] in ids)
        and all(j["role"] == "consumer" and j["prior"] is None for j in jobs),
        "unmatched comparisons",
    )
    return jobs


def arm(job):
    return "ALT" if job["model_slot"] == "alternative" else job["experiment"]


def encrypt(cipher, path, data, aad):
    nonce = os.urandom(12)
    value = nonce + cipher.encrypt(nonce, canonical(data), aad.encode())
    with path.open("xb") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())


def decrypt(cipher, path, aad):
    check(
        not path.is_symlink() and path.stat().st_size <= 32 * 1024**2, "invalid event"
    )
    raw = path.read_bytes()
    return decode(cipher.decrypt(raw[:12], raw[12:], aad.encode()))


class Budget:
    pooled = True

    def __init__(self, commit):
        self.commit = commit
        self.limit = allowance.status()["limit_milli"]
        self.holds = []

    def reserve(self, operation, category, amount, *, feature=None):
        kind = (
            feature
            or {"inference": "agent", "warehouse": "warehouse", "index": "search"}[
                category
            ]
        )
        hold = allowance.reserve(
            operation, kind, binding=self.commit, category=category, minimum=amount
        )
        hold.check()
        self.holds.append(hold)
        return hold


class Bound(Run):
    """Parameters, including the protected question, are always server-bound."""

    def sql(self, sql, label=None, params=None):
        if params:
            sql = sql.replace("%s", "?").replace("%%", "%")
        return super().sql(sql, label, params)


def defaults(run, target, specs):
    pins = {}
    for name, spec in specs.items():
        rows = run.rows("show versions in agent " + target.ai + "." + name)
        (live,) = [r for r in rows if str(r["is_default"]).lower() == "true"]
        check(
            live["name"].startswith("VERSION$")
            and live["name"][8:].isdigit()
            and int(live["name"][8:]) > 1
            and yaml.safe_load(live["agent_spec"]) == yaml.safe_load(spec),
            "changed comparison specification",
        )
        pins[name] = live["name"]
    return pins


def scope_for(job, cfg, pins, rights, build_ids):
    prefix = arm(job) + "_"
    check(bool(pins) and all(name.startswith(prefix) for name in pins), "mixed arm")
    entries = {name.removeprefix(prefix): name for name in pins}
    entries.update({k: prefix + v for k, v in runtime.ENDPOINTS.items()})
    return dict(
        environment="DEV",
        release=cfg["release"],
        manifest=digest(cfg),
        data=cfg["source"],
        corpus=cfg["corpus"],
        code=cfg["commit"],
        harness=build_ids["harness"],
        serving=build_ids["serving"],
        experiment=job["experiment"],
        model_slot=job["model_slot"],
        entrypoints=entries,
        model=ALTERNATIVE if arm(job) == "ALT" else BASE,
        versions={**pins, **{k.removeprefix(prefix): v for k, v in pins.items()}},
        persona=job["role"],
        role="OILGAS_DEV_VALIDATOR",
        principal="OILGAS_DEV_VALIDATOR_SVC",
        grants=rights,
        configuration=digest([job["experiment"], pins]),
        budget={"seconds": 60, "tokens": 8000},
        reservation_milli=500 if job["topology"] in ("router", "flat") else 350,
    )


def approved_packets(t, ontology, day):
    resolver = Resolver(t, ontology=ontology)
    values = set()
    for key, term in resolver.terms.items():
        packet = resolver.packet(
            [key], term["domain"], {"structured"}, date.fromisoformat(day)
        )
        values.add(digest(packet))
        values.add(digest(dict(release=t.release, bindings=packet["bindings"])))
    return sorted(values)


class Native:
    def __init__(self, target, run, budget):
        self.target, self.run, self.budget = target, run, budget
        self.evidence = {}

    def agent(self, name, version, question, thread):
        check(
            not thread
            and self.run.role == "OILGAS_DEV_VALIDATOR"
            and name.startswith(self.target.ai + "."),
            "invalid comparison route",
        )
        hold = self.budget.holds[-1]
        hold.check()
        start = self.run.deadline
        self.run.deadline = min(start, hold.deadline)
        try:
            msg = dict(
                messages=[dict(role="user", content=[dict(type="text", text=question)])]
            )
            (raw,) = self.run.sql(
                "select snowflake.cortex.data_agent_run(?,?)",
                params=(name + "!" + version, canonical(msg).decode()),
            ).fetchone()
            body = json.loads(raw) if isinstance(raw, str) else raw
            self.evidence = dict(query=self.run.cur.sfqid, children=[])
            body["content"] = [x for x in body["content"] if x["type"] != "thinking"]
            for block in body["content"]:
                data = block.get("tool_result", {})
                if (
                    data.get("type") == "agent_router"
                    and data.get("status") == "success"
                ):
                    (payload,) = [
                        p["json"] for p in data["content"] if p["type"] == "json"
                    ]
                    self.evidence["children"].append(read_child(self.run, payload))
            hold.check()
            return body
        finally:
            self.run.deadline = start


def explicit(scope, run, key, cfg, reg, ontology, specs):
    t = Target("DEV", cfg["release"])
    prefix = scope["experiment"] + "_"
    contextual = scope["experiment"] == "E5"
    manifest = dict(
        namespace=t.ai,
        release=t.release,
        role=scope["role"],
        principal=scope["principal"],
        versions={k.removeprefix(prefix): v for k, v in scope["versions"].items()},
        scopes=["structured", "operations", "knowledge", "completions"]
        if contextual
        else ["structured"],
        data=cfg["source"],
        corpus=cfg["corpus"],
        candidate=cfg,
        review_digest=cfg["config"]["review_digest"],
        capabilities=reg,
        capability_digest=digest(reg),
        ontology=ontology if contextual else None,
    )

    @contextmanager
    def fresh():
        with sf.connect(
            account=os.environ["SNOWFLAKE_ACCOUNT"],
            user=scope["principal"],
            role=scope["role"],
            private_key=key,
            paramstyle="qmark",
            warehouse="OILGAS_DEV_QUERY_WH",
            login_timeout=15,
            network_timeout=100,
            enable_server_session_keep_alive_auto_detection=False,
            session_parameters=dict(
                QUERY_TAG="OILGAS_DEV_MATCHED",
                STATEMENT_TIMEOUT_IN_SECONDS=90,
                USE_CACHED_RESULT=False,
            ),
        ) as conn:
            r = Bound(conn)
            r.role = scope["role"]
            r.deadline = run.deadline
            yield r

    def authorize(r, m):
        return m == manifest and defaults(r, t, specs) == {
            k: scope["versions"][k] for k in specs
        }

    def execute(question, budget, operation, thread):
        def reserve(kind, request):
            budget.reserve(
                digest([operation, kind, request]),
                "inference",
                100 if kind == "planning" else 350,
                feature=kind,
            )

        engine = Investigation(
            t, manifest, fresh, authorize, reserve, prefix=prefix, model=scope["model"]
        )
        return asyncio.run(
            engine.ask(
                question,
                cfg["config"]["as_of"],
                timeout=min(115, run.deadline - monotonic()),
            )
        )

    return execute


def batch(t, cfg, reg, ontology, jobs, root, cipher, build_ids):
    experiment = arm(jobs[0])
    specs = variants(t, experiment, ontology=ontology)
    budget = Budget(cfg["commit"])
    op = digest([digest(cfg), digest(jobs)])
    extra = [("USAGE", "SCHEMA", t.schema(n)) for n in ("MART", "AI", "KNOWLEDGE")]
    extra += [
        ("SELECT", "TABLE", t.schema("KNOWLEDGE") + "." + n)
        for n in ("KNOWLEDGE_DOC_SOURCE", "COMPLETIONS_DOC_SOURCE")
    ]
    extra.append(
        ("SELECT", "VIEW", t.schema("KNOWLEDGE") + ".APPROVED_DOCUMENT_REVISIONS")
    )
    count = 0
    interrupted = False
    packets = (
        approved_packets(t, ontology, cfg["config"]["as_of"])
        if runtime.CONDITIONS[jobs[0]["experiment"]][1]
        else []
    )
    docs = runtime.CONDITIONS[jobs[0]["experiment"]][2] != "off"
    with (
        session() as admin,
        grants(admin, t, extra + list(objects(t, specs))) as rights,
        principal(admin, "DEV_VALIDATOR", server_bindings=True) as (validator, key),
        search_owner(admin, t) as owner,
        serving(owner, t, budget, op) if docs else nullcontext(),
        warehouse(admin, budget, op, "DEV_AUTHOR", 590),
    ):
        run = Bound(validator.con)
        run.role = validator.role
        run.deadline = admin.deadline
        run.sql("alter session set use_cached_result=false")
        pins = defaults(run, t, specs)
        truth = root / "oracle.bin"
        if not truth.exists():
            values, queries = runtime.references(run, t)
            encrypt(
                cipher,
                truth,
                dict(manifest=digest(cfg), truth=values, queries=queries),
                digest(cfg),
            )
        for job in jobs:
            if run.deadline - monotonic() < 120:
                break
            ident = digest(job)
            scope = scope_for(job, cfg, pins, rights, build_ids)
            scope["approved_packets"] = packets
            # Persist intent before dispatch. An interrupted call is not silently repeated.
            put(root / (ident + ".start"), dict(scope=digest(scope), job=ident))
            client = Native(t, run, budget)
            begin = len(budget.holds)
            receipt, raw = runtime.execute(
                job,
                scope,
                client,
                budget,
                digest([op, ident]),
                explicit=explicit(scope, run, key, cfg, reg, ontology, specs),
            )
            check(defaults(run, t, specs) == pins, "agent drift")
            event = dict(
                scope=scope,
                receipt=receipt,
                raw=raw,
                observed=client.evidence,
                reservations=[h.id for h in budget.holds[begin:]],
            )
            encrypt(cipher, root / (ident + ".bin"), event, ident)
            count += 1
            if raw.get("status") in ("failed", "TIMEOUT", "ERROR") or raw.get("error"):
                interrupted = True
                break
    return count, interrupted


def replay(cfg, jobs, root, cipher, cases):
    e = os.environ
    evidence = signed(
        read(private("COMPARISON_PROOFS")),
        e["OILGAS_VALIDATOR_PUBLIC"],
        "dev-comparison",
        e["OILGAS_LOCATOR"],
    )
    check(
        evidence["manifest"] == digest(cfg)
        and evidence["matrix"] == digest(jobs)
        and evidence["catalog"] == digest(cases),
        "mismatched comparison proof",
    )
    oracle = decrypt(cipher, root / "oracle.bin", digest(cfg))
    check(
        oracle["manifest"] == digest(cfg) and evidence["oracle"] == digest(oracle),
        "oracle drift",
    )
    scores = {}
    requests = set()
    for j in jobs:
        ident = digest(j)
        event = decrypt(cipher, root / (ident + ".bin"), ident)
        receipt, scope, raw = event["receipt"], event["scope"], event["raw"]
        proof = evidence["proofs"][ident]
        check(
            scope["manifest"] == digest(cfg)
            and event["reservations"]
            and evidence["events"][ident] == digest(event)
            and proof["request_id"] not in requests
            and receipt["job"] == j
            and receipt["scope"] == digest(scope)
            and receipt["response"] == digest(raw)
            and scope["environment"] == "DEV"
            and proof["model"] == scope["model"],
            "detached or reused observation",
        )
        requests.add(proof["request_id"])
        verdict = runtime.assess(
            j, scope, receipt, raw, proof, oracle["truth"], labels=evidence["labels"]
        )
        scores[ident] = dict(
            score=verdict, request_id=proof["request_id"], evidence=digest(event)
        )
    return dict(mode="OFFLINE_REPLAY", assignments=scores)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "install", "run", "replay"))
    parser.add_argument("--candidate")
    parser.add_argument("--arm", choices=ARMS)
    args = parser.parse_args()
    jobs = assignments(private("COMPARISON_MATRIX"))
    if args.action == "check":
        print("Frozen assignments", len(jobs), dict(Counter(map(arm, jobs))), "OFFLINE")
        return
    cfg = read(private("COMPARISON_BUNDLE") / "candidate.json")
    t = Target("DEV", cfg["release"])
    future(t)
    check(
        cfg["environment"] == "DEV" and args.candidate == digest(cfg),
        "different DEV candidate",
    )
    approved = for_manifest(cfg)
    ontology = approved["ontology"]
    reg = build(t)
    check(digest(reg) == cfg["config"]["capability_digest"], "semantic registry drift")
    identities = builds()
    cases, _ = runtime.catalog()
    check(all(c.get("question") for c in cases.values()), "protected catalog required")
    root = private("CAMPAIGN_STATE") / ("dev-" + args.candidate)
    root.mkdir(exist_ok=True, mode=0o700)
    key = private("SESSION_KEY_FILE").read_bytes()
    check(len(key) == 32, "invalid private key material")
    cipher = AESGCM(hmac.digest(key, b"comparison/v1", hashlib.sha256))
    if args.action == "replay":
        result = replay(cfg, jobs, root, cipher, cases)
        destination = root / ("replay-" + digest(result) + ".json")
        if not destination.exists():
            put(destination, result)
        print(
            result["mode"],
            dict(Counter(x["score"] for x in result["assignments"].values())),
        )
        return
    for name in ARMS:
        if args.arm and args.arm != name:
            continue
        if args.action == "install":
            op = "compare_" + digest([args.candidate, name])[:18]
            with (
                allowance.lease(op, "compare", binding=cfg["commit"]) as hold,
                session() as admin,
                principal(admin, "DEV_CI") as (owner, _),
            ):
                owner.deadline = hold.deadline
                install(owner, t, name, op, ontology=ontology)
                hold.check()
            continue
        pending = [
            j
            for j in jobs
            if arm(j) == name and not (root / (digest(j) + ".bin")).exists()
        ]
        while pending:
            check(
                not any((root / (digest(j) + ".start")).exists() for j in pending),
                "incomplete execution requires reconciliation",
            )
            n, interrupted = batch(
                t, cfg, reg, ontology, pending, root, cipher, identities
            )
            print("Unscored live captures", n, "remaining in arm", len(pending) - n)
            check(n > 0 and not interrupted, "interrupted comparison window")
            pending = pending[n:]


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit("Comparison stopped: " + type(exc).__name__) from None
