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
from datetime import date, datetime, timezone
from collections import Counter
from contextlib import contextmanager, nullcontext, ExitStack
from threading import Lock
from contextvars import ContextVar
import hashlib
import hmac
import json
import os
import re
from time import monotonic

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import yaml

from ai.ci.semantic import Target
from ai.control_plane.qualification import check, frozen, identifier, instant
from ai.control_plane.trust import builds, decode, read, signed
from ai.evals import runtime
from ai.knowledge.authorization import future
from ops.lab import dev_review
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

    def __init__(self, commit, windows):
        self.commit = commit
        self.limit = allowance.status()["limit_milli"]
        self.holds = []
        self.windows = windows
        self.charges = None
        self.lock = Lock()

    def reserve(self, operation, category, amount, *, feature=None):
        kind = (
            feature
            or {"inference": "agent", "warehouse": "warehouse", "index": "search"}[
                category
            ]
        )
        with self.lock:
            stack = self.charges if category == "inference" else self.windows
            check(stack is not None, "unscoped comparison")
            hold = stack.enter_context(
                allowance.lease(
                    operation,
                    kind,
                    binding=self.commit,
                    category=category,
                    minimum=amount,
                )
            )
            hold.check()
            self.holds.append(hold)
            return hold


class Bound(Run):
    """Parameters, including the protected question, are always server-bound."""

    def sql(self, sql, label=None, params=None):
        if params:
            # Replace bind markers only. Quoted SQL literals such as LIKE
            # '%sample%' are data, including when literals contain %s.
            sql = re.sub(
                r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|%s|%%""",
                lambda m: "?" if m[0] == "%s" else m[0].replace("%%", "%"),
                sql,
            )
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
                messages=[
                    dict(role="user", content=[dict(type="text", text=question)])
                ],
                client_metadata={"request": self.operation},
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
    active = ContextVar("comparison_connection")
    manifest = dict(
        namespace=t.ai,
        release=t.release,
        role=scope["role"],
        principal=scope["principal"],
        account=os.environ["OILGAS_LOCATOR"],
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
            r.query_tag = "OILGAS_DEV_MATCHED"
            r.deadline = run.deadline
            r.sql("use secondary roles none")
            check(
                r.sql(
                    "select current_account(),current_role(),current_user()"
                ).fetchone()
                == (manifest["account"], r.role, scope["principal"]),
                "wrong comparison identity",
            )
            token = active.set(r)
            try:
                yield r
            finally:
                active.reset(token)

    def authorize(r, m):
        return m == manifest and defaults(r, t, specs) == {
            k: scope["versions"][k] for k in specs
        }

    def execute(question, budget, operation, thread):
        def reserve(kind, request):
            connection = active.get()
            hold = budget.reserve(
                digest([operation, kind, request]),
                "inference",
                100 if kind == "planning" else 350,
                feature=kind,
            )
            connection.deadline = min(connection.deadline, hold.deadline)
            return hold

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
    windows = ExitStack()
    budget = Budget(cfg["commit"], windows)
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
        windows,
        session() as admin,
        grants(admin, t, extra + list(objects(t, specs))) as rights,
        principal(admin, "DEV_VALIDATOR", server_bindings=True) as (validator, key),
        search_owner(admin, t) as owner,
        serving(owner, t, budget, op) if docs else nullcontext(),
        warehouse(admin, budget, op, "DEV_AUTHOR", 590),
    ):
        run = Bound(validator.con)
        run.role = validator.role
        run.deadline = min([admin.deadline, *[h.deadline for h in budget.holds]])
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
            client.operation = digest([op, ident])
            started = datetime.now(timezone.utc)
            begin = len(budget.holds)
            with ExitStack() as charges:
                budget.charges = charges
                try:
                    receipt, raw = runtime.execute(
                        job,
                        scope,
                        client,
                        budget,
                        digest([op, ident]),
                        explicit=explicit(scope, run, key, cfg, reg, ontology, specs),
                    )
                finally:
                    budget.charges = None
            check(defaults(run, t, specs) == pins, "agent drift")
            event = dict(
                scope=scope,
                receipt=receipt,
                raw=raw,
                observed=client.evidence,
                reservations=[h.id for h in budget.holds[begin:]],
                started_at=started.isoformat(),
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
            encrypt(cipher, root / (ident + ".bin"), event, ident)
            count += 1
            if raw.get("status") in ("failed", "TIMEOUT", "ERROR") or raw.get("error"):
                interrupted = True
                break
    return count, interrupted


def _pair_usage(event, proof, cutoff):
    """Read actual router and delegated records only when used for matched cost."""
    from ops.observe import telemetry
    from ops.traces import thread_tables
    from ops.usage import correlate, verified_rates

    scope = event["scope"]
    raw = event["raw"]
    native = proof["native"]
    usage = proof["usage"]
    tag = "OILGAS_V3_DEV_VALIDATOR"
    role = scope["role"]
    account = os.environ["OILGAS_LOCATOR"]
    check(
        usage["account"] == account
        and usage["event"] == digest(event)
        and instant(event["finished_at"]) <= instant(usage["observed_at"]) <= cutoff
        and all(
            identifier(usage["extracts"][k])
            for k in ("meters", "queries", "spans", "prices")
        )
        and usage["prices"],
        "DEV measurement provenance",
    )
    receipt = event["receipt"]
    query = event["observed"]["query"]
    root = proof["request_id"]
    local = receipt["operation"]
    issued = raw.get("request_id") or raw.get("metadata", {}).get("request_id")
    if not issued:
        check(
            any(
                s.get("request_id") == root
                and s.get("query_id") == query
                and s.get("event_name") == "CORTEX_AGENT_REQUEST"
                and s.get("client_metadata") == {"request": local}
                for s in usage["spans"]
            ),
            "missing provider identity",
        )
    else:
        check(issued == root, "wrong provider")
    base = dict(
        query=query,
        model=scope["model"],
        release=scope["release"],
        role=role,
        account=account,
        environment="DEV",
        query_tag=tag,
        principal=digest(scope["principal"]),
    )
    master = scope["entrypoints"]["router"]
    check(
        native["endpoint"]
        == Target("DEV", scope["release"]).ai
        + "."
        + master
        + "!"
        + scope["versions"][master],
        "unverified router pin",
    )
    master_receipt = dict(
        base,
        request=local,
        provider_request=root,
        agent=master,
        version=scope["versions"][master],
        tools=[],
    )
    receipts = [master_receipt]
    children = {r["child"]: r for r in event["observed"]["children"]}
    check(len(children) == len(event["observed"]["children"]), "duplicate children")
    use = {
        b["tool_use"]["tool_use_id"]: b["tool_use"]["name"]
        for b in raw["content"]
        if b["type"] == "tool_use"
    }
    for b in raw["content"]:
        if b["type"] != "tool_result":
            continue
        result = b["tool_result"]
        tid = result["tool_use_id"]
        check(
            use.pop(tid, None) == result["name"]
            and result["type"] == "agent_router"
            and result["status"] == "success",
            "undelivered route",
        )
        master_receipt["tools"].append(
            dict(id=tid, name=result["name"], status=result["status"])
        )
        (transfer,) = [r["json"] for r in result["content"] if r.get("type") == "json"]
        child = children.pop(transfer["request_id"])
        tables = thread_tables(transfer, child)
        name = transfer["subagent_name"].split(".")[-1]
        check(
            transfer["subagent_name"] == Target("DEV", scope["release"]).ai + "." + name
            and name.startswith(scope["experiment"] + "_"),
            "foreign delegation",
        )
        body = child["sql"]["messages"][0]["message_payload"]
        tools = [
            dict(
                id=v["tool_use_id"],
                name=v["name"],
                status=v["status"],
                queries=[
                    q for q, s in tables.items() if s["tool_use_id"] == v["tool_use_id"]
                ],
            )
            for v in (
                b["tool_result"] for b in body["content"] if b["type"] == "tool_result"
            )
        ]
        statements = []
        for q, tbl in tables.items():
            sql = tbl["sql"]
            data = tbl["result_set"]["data"]
            observed = proof["verified_queries"][q]
            check(
                observed["sql_hash"] == hashlib.sha256(sql.encode()).hexdigest()
                and re.fullmatch(
                    re.escape(Target("DEV", scope["release"]).ai) + r"\.[A-Z0-9_]+",
                    observed["view"],
                ),
                "wrong SQL source",
            )
            statements.append(
                dict(
                    query=q,
                    sql=observed["sql_hash"],
                    view=observed["view"],
                    rows=digest(data),
                )
            )
        receipts.append(
            dict(
                base,
                agent=name,
                version=scope["versions"][name],
                thread=child["thread"],
                message=child["message"],
                provider_request=child["child"],
                provider_parent=root,
                request=tid,
                tools=tools,
                source_queries=[child["query"]],
                queries=statements,
            )
        )
    check(not use and not children and len(receipts) > 1, "incomplete DEV route")
    target = dict(
        principal=digest(scope["principal"]),
        role=role,
        release=scope["release"],
        account=account,
        environment="DEV",
        model=scope["model"],
        harness=scope["harness"],
        serving=scope["serving"],
        control=scope["configuration"],
        seal=scope["manifest"],
        started_at=event["started_at"],
        finished_at=event["finished_at"],
    )
    projected = telemetry(
        dict(
            trace=dict(target, id=local, elapsed_ms=round(receipt["elapsed"] * 1000)),
            principal=target["principal"],
            role=role,
            result=dict(receipts=receipts),
        )
    )
    context = dict(
        target,
        link=projected["link"],
        versions=scope["versions"],
        service_principal=target["principal"],
    )
    verified_rates(usage, event["started_at"])
    measurement = correlate(
        projected,
        scope=context,
        verdict="PASS",
        **{
            k: usage[k]
            for k in ("meters", "queries", "spans", "messages", "services", "prices")
        },
    )
    check(
        not measurement["missing"] and measurement["currency_amount"] is not None,
        "unresolved matched DEV costs",
    )
    return dict(
        currency_amount=str(measurement["currency_amount"]),
        ids=measurement["provider_requests"]
        + measurement["query_ids"]
        + measurement["allocation_ids"],
        model=scope["model"],
        principal=target["principal"],
        currency="USD",
        observed=digest(usage),
    )


def _bind_tools(job, event, proof):
    """Check passing comparator claims against original provider tool blocks."""
    from ops.traces import thread_tables

    scope = event["scope"]
    answer = event["raw"]
    observation = proof["observation"]
    expected = proof["native"]["endpoint"]
    name = expected.rsplit(".", 1)[-1].split("!")[0]
    check(
        name in scope["versions"] and expected.endswith("!" + scope["versions"][name]),
        "unapproved endpoint",
    )
    children = {r["child"]: r for r in event["observed"]["children"]}
    check(len(children) == len(event["observed"]["children"]), "duplicate child")
    tools = set()
    statements = {}
    delegated = []

    def capture(blocks):
        pending = {}
        for b in blocks:
            if b["type"] == "tool_use":
                v = b["tool_use"]
                key = v["tool_use_id"]
                check(
                    key and key not in tools and not v.get("client_side_execute"),
                    "ambiguous tool",
                )
                pending[key] = v
                tools.add(key)
            if b["type"] != "tool_result":
                continue
            result = b["tool_result"]
            v = pending.pop(result["tool_use_id"])
            check(
                (result["name"], result["type"]) == (v["name"], v["type"])
                and result["status"] == "success",
                "detached tool result",
            )
            for part in result["content"]:
                data = part.get("json")
                if not isinstance(data, dict):
                    continue
                if v["type"] == "agent_router":
                    sub = children.pop(data["request_id"])
                    thread_tables(data, sub)
                    agent = data["subagent_name"].split(".")[-1]
                    check(
                        agent in scope["versions"]
                        and data["subagent_name"]
                        == Target("DEV", scope["release"]).ai + "." + agent
                        and agent.startswith(arm(job) + "_"),
                        "different native child",
                    )
                    delegated.append(agent[len(arm(job)) + 1 :])
                    child = sub["sql"]["messages"][0]["message_payload"]
                    capture(child["content"])
                if "result_set" in data:
                    q = data["query_id"]
                    check(
                        q and q not in statements and data["sql"], "reused SQL evidence"
                    )
                    statements[q] = data
        check(not pending, "unpaired tool")

    capture(answer["content"])
    check(not children, "unused child capture")
    if job["topology"] == "router" and observation["status"] == "OK":
        check(observation["route"] + "_AGENT" in delegated, "wrong comparator route")
    q = observation.get("query_id")
    if q in statements:
        detail = proof["verified_queries"][q]
        payload = statements[q]["result_set"]
        check(
            detail["sql_hash"]
            == hashlib.sha256(statements[q]["sql"].encode()).hexdigest()
            and payload["resultSetMetaData"]["numRows"] == len(payload.get("data", []))
            and detail["source_rows"] == digest(payload.get("data", [])),
            "detached comparison statement",
        )


def replay(cfg, jobs, root, cipher, cases, *, approved=None, after=None):
    e = os.environ
    envelope = read(private("COMPARISON_PROOFS"))
    evidence = signed(
        envelope,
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
    controls = {
        j["case"]
        for j in jobs
        if j["experiment"] == "E1"
        and j["topology"] == "router"
        and j["model_slot"] == "baseline"
    }
    matched_ids = set()
    requests = set()
    used_queries = set()
    holds = set()
    identities = builds()
    check(
        set(evidence["proofs"]) == set(evidence["events"]) == set(map(digest, jobs)),
        "comparison membership",
    )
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
        if approved is not None:
            # Bind the independent observer to the actual encrypted captures.
            prefix = arm(j) + "_"
            pins = {k: v for k, v in scope["versions"].items() if k.startswith(prefix)}
            expected = scope_for(j, cfg, pins, scope["grants"], identities)
            expected["approved_packets"] = scope["approved_packets"]
            start, end = instant(event["started_at"]), instant(event["finished_at"])
            check(
                scope == expected
                and start <= end <= instant(envelope["body"]["issued"])
                and (after is None or start > after)
                and identifier(proof["request_id"])
                and len(set(event["reservations"])) == len(event["reservations"])
                and not holds.intersection(event["reservations"])
                and receipt["elapsed"] > 0
                and scope["configuration"] == approved["arms"][arm(j)]
                and digest(scope["grants"]) == approved["grants"][arm(j)]
                and digest(scope["approved_packets"]) == approved["packets"][arm(j)],
                "unapproved comparison arm",
            )
            holds.update(event["reservations"])
            observed = event["observed"]
            executed = (
                [observed.get("query")]
                if j["topology"] != "explicit"
                else [r["query"] for r in raw["receipts"].values() if r.get("query")]
            )
            witnesses = proof["history"]
            check(
                executed
                and set(executed) == set(witnesses)
                and len(executed) == len(witnesses)
                and not used_queries.intersection(executed)
                and all(
                    identifier(q)
                    and witnesses[q]["query_id"] == q
                    and witnesses[q]["execution_status"] == "SUCCESS"
                    and witnesses[q]["role_name"] == scope["role"]
                    and witnesses[q]["principal"] == digest(scope["principal"])
                    and start
                    <= instant(witnesses[q]["start_time"])
                    <= instant(witnesses[q]["end_time"])
                    <= end
                    for q in executed
                ),
                "unmatched execution history",
            )
            used_queries.update(executed)
            if j["topology"] != "explicit":
                source = proof["native"]
                metadata = raw.get("metadata", {})
                provider = raw.get("request_id") or metadata.get("request_id")
                if not provider:
                    matches = [
                        s
                        for s in source["spans"]
                        if s.get("event_name") == "CORTEX_AGENT_REQUEST"
                        and s.get("query_id") == executed[0]
                        and s.get("principal_role") == scope["role"]
                        and s.get("principal") == digest(scope["principal"])
                        and s.get("client_metadata")
                        == {"request": receipt["operation"]}
                        and s.get("version_name") == receipt["endpoint"].split("!")[-1]
                    ]
                    (recorded,) = matches
                    provider = recorded["request_id"]
                check(
                    source["query"] == executed[0]
                    and source["response"] == digest(raw)
                    and source["request_id"] == proof["request_id"]
                    and source["model"]
                    == scope["model"]
                    == metadata.get("orchestration_model")
                    and source["endpoint"] == receipt["endpoint"]
                    and source["request_id"] == provider
                    and source["tools"]
                    == digest(
                        [
                            b
                            for b in raw["content"]
                            if b["type"] in ("tool_use", "tool_result")
                        ]
                    )
                    and source["children"] == digest(observed["children"]),
                    "detached native comparison evidence",
                )
            else:
                check(
                    proof["request_id"] == raw["request"],
                    "explicit request disagreement",
                )
        verdict = runtime.assess(
            j, scope, receipt, raw, proof, oracle["truth"], labels=evidence["labels"]
        )
        if approved is not None and verdict == "PASS" and j["topology"] != "explicit":
            _bind_tools(j, event, proof)
        scores[ident] = dict(
            score=verdict, request_id=proof["request_id"], evidence=digest(event)
        )
        if approved is not None:
            if (
                j["case"] in controls
                and j["topology"] == "router"
                and j["model_slot"] == "baseline"
                and j["experiment"] in ("E1", "E5")
                and verdict == "PASS"
                and cases[j["case"]]["status"] == "OK"
            ):
                performance = _pair_usage(
                    event, proof, instant(envelope["body"]["issued"])
                )
                check(
                    not matched_ids.intersection(performance["ids"]),
                    "reused DEV metering",
                )
                matched_ids.update(performance.pop("ids"))
                scores[ident]["performance"] = performance
            scores[ident].update(
                observed=digest(proof),
                executed=event["started_at"],
                latency_ms=round(1000 * receipt["elapsed"]),
            )
    return dict(mode="OFFLINE_REPLAY", assignments=scores)


def replay_for(item, approved, *, after=None):
    """Replay from protected captures, with the owner-approved DEV → PROD linkage."""
    cfg = read(private("COMPARISON_BUNDLE") / "candidate.json")
    dev = Target("DEV", cfg["release"])
    future(dev)
    reviewed = dev_review(cfg)
    check(
        cfg["environment"] == "DEV"
        and digest(cfg) == approved["manifest"]
        and cfg["commit"] == item["commit"]
        and cfg["source"] == item["source"]
        and cfg["corpus"] == item["corpus"]
        and cfg["config"]["capability_digest"]
        == digest(build(dev))
        == approved["capabilities"]
        and cfg["config"]["review_digest"] == approved["review"]
        and digest(reviewed["ontology"]) == approved["ontology"]
        and approved["baseline_model"] == BASE
        and approved["alternative_model"] == ALTERNATIVE
        and item["runtime"]["model"] == BASE
        and approved["target"] == digest(item),
        "unmatched DEV and PROD scope",
    )
    jobs = assignments(private("COMPARISON_MATRIX"))
    key = private("SESSION_KEY_FILE").read_bytes()
    check(len(key) == 32, "comparison cipher")
    cipher = AESGCM(hmac.digest(key, b"comparison/v1", hashlib.sha256))
    return replay(
        cfg,
        jobs,
        private("CAMPAIGN_STATE") / ("dev-" + digest(cfg)),
        cipher,
        runtime.catalog()[0],
        approved=approved,
        after=after,
    )["assignments"]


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
    approved = dev_review(cfg)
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
