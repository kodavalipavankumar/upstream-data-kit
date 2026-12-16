"""One serving boundary for ordinary callers and isolated validation."""

from dataclasses import dataclass, field
from time import monotonic
import re

from ai.ci.semantic import Target
from ai.control_plane.deploy import route
from ai.control_plane.evidence import PLANE, definition, _owner
from ai.control_plane.trust import runtime
from ai.orchestration.investigation import Investigation
from ai.release.snapshot import digest

SCOPES = {"structured", "operations", "completions", "knowledge", "mcp"}
PUBLIC = {
    "agent",
    "view",
    "columns",
    "units",
    "rows",
    "citations",
    "status",
    "grain",
    "period",
    "limitations",
    "coverage",
}
RESULT_PATHS = {"CLARIFY", "UNSUPPORTED", "NO_DATA", "AMBIGUOUS"}


@dataclass(frozen=True)
class Access:
    account: str
    principal: str
    role: str
    tenant: str
    scopes: tuple
    policy: str
    pinned: tuple
    lane: str
    authorization_query: str = field(default="", compare=False)


def resolve_access(run, lane, operation=""):
    if lane == "active":
        pinned = route(run)
    elif lane == "canary" and operation:
        _owner(run, "PROD_CONSUMER")
        rows = run.sql(
            "select release_id,digest,endpoint from "
            + PLANE
            + "CANARY_ROUTE where operation_id=%s",
            params=(operation,),
        ).fetchall()
        pinned = rows[0] if len(rows) == 1 else None
    elif lane == "validation":
        _owner(run, "VALIDATOR")
        rows = run.sql(
            "select release_id,digest,endpoint from " + PLANE + "VALIDATION_ROUTE"
        ).fetchall()
        pinned = rows[0] if len(rows) == 1 else None
    else:
        raise PermissionError("unknown lane")
    if (
        not pinned
        or not re.fullmatch(r"R[0-9]{4,10}", pinned[0])
        or int(pinned[0][1:]) < 9
        or not re.fullmatch("[a-f0-9]{64}", pinned[1])
    ):
        raise PermissionError("no qualified route")
    account, user, role = run.sql(
        "select current_account(),current_user(),current_role()"
    ).fetchone()
    if not account or not user or role != run.role:
        raise PermissionError("caller identity")
    rights = run.sql(
        "select tenant_id,scope_name,policy_hash from "
        + PLANE
        + "CALLER_ENTITLEMENTS where release_digest=%s and lane=%s",
        params=(pinned[1], "active" if lane == "canary" else lane),
    ).fetchall()
    if (
        not rights
        or len(set(rights)) != len(rights)
        or len({(t, p) for t, s, p in rights}) != 1
        or any(s not in SCOPES for t, s, p in rights)
    ):
        raise PermissionError("ambiguous scope")
    tenant, _, policy = rights[0]
    if not tenant or not re.fullmatch("[0-9a-f]{64}", policy):
        raise PermissionError("scope binding")
    return Access(
        account,
        user,
        role,
        tenant,
        tuple(sorted(s for _, s, _ in rights)),
        policy,
        tuple(pinned),
        lane,
        run.cur.sfqid,
    )


def present(result, cfg):
    path = result["path"]
    if path not in cfg["paths"] and path not in RESULT_PATHS:
        raise PermissionError("unreviewed path")
    if result["status"] not in (
        "OK",
        "PARTIAL",
        "AMBIGUOUS",
        "UNSUPPORTED",
        "NO_DATA",
        "CLARIFY",
    ):
        raise PermissionError("unverified result")

    def safe(value):
        if isinstance(value, dict):
            if any(
                not isinstance(k, str)
                or k.lower()
                in {
                    "sql",
                    "query",
                    "question",
                    "prompt",
                    "raw",
                    "reasoning",
                    "trace",
                    "receipt",
                    "token",
                    "statements",
                    "url",
                    "href",
                    "html",
                    "javascript",
                    "explanation_raw",
                }
                for k in value
            ):
                raise PermissionError("nonpublic output")
            return {k: safe(v) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [safe(v) for v in value]
        if isinstance(value, str) and (
            len(value) > 8192
            or re.search(
                r"(?i)<\s*/?\s*(?:script|iframe|svg|img|object)\b|javascript\s*:|https?://|data:text/html",
                value,
            )
        ):
            raise PermissionError("unsafe presentation")
        if value is None or type(value) in (str, int, bool, float):
            return value
        raise ValueError("untyped result")

    public = {
        k: {name: value for name, value in v.items() if name in PUBLIC}
        for k, v in result["evidence"].items()
    }
    summary = {
        k: v
        for k, v in result.get("synthesis", {}).items()
        if k
        in {
            "table",
            "chart",
            "response",
            "tables",
            "unavailable",
            "observations",
            "limitations",
            "status",
            "missing",
            "answer",
            "claims",
            "clarification",
            "conclusions",
            "columns",
            "rows",
            "units",
            "comparisons",
        }
    }
    return safe(
        dict(status=result["status"], path=path, evidence=public, synthesis=summary)
    )


def serving_manifest(identity, owner, observed, delegate):
    rid, seal, _ = identity.pinned
    t = Target("PROD", rid)
    graph, config = owner["graph"], owner["expected"]["runtime"]
    versions = {k: v["version"] for k, v in observed["versions"].items()}
    return dict(
        namespace=t.ai,
        release=rid,
        principal=identity.principal,
        role=identity.role,
        seal=seal,
        data=graph["config"]["source_snapshot"],
        corpus=graph["corpus"],
        versions=versions,
        scopes=list(identity.scopes),
        grants=digest(observed["grants"]),
        candidate=owner["candidate"],
        external=owner["external"],
        delegate=delegate.subject if delegate else None,
        delegated_policy=delegate.policy if delegate else None,
        capabilities=owner["capabilities"],
        capability_digest=config["capabilities"],
        ontology=owner["ontology"],
        review_digest=config["review"],
        revoked=owner["policy"]["revoked"],
        runtime=config,
        tenant=identity.tenant,
        account=identity.account,
        lane=identity.lane,
    )


class Consumer:
    def __init__(
        self,
        session,
        reader,
        threads,
        reserve,
        *,
        lane="active",
        audit=None,
        delegate=None,
        operation="",
        attest=None,
    ):
        self.session, self.reader, self.threads, self.reserve = (
            session,
            reader,
            threads,
            reserve,
        )
        self.lane, self.audit = lane, audit
        self.delegate, self.operation, self.attest = delegate, operation, attest

    def current(self):
        with self.session() as run:
            identity = resolve_access(run, self.lane, self.operation)
        rid, seal, endpoint = identity.pinned
        owner, observed = self.reader.load(seal)
        graph, expected = owner["graph"], owner["expected"]
        config = runtime(graph, expected)
        if (
            identity.account != self.reader.account
            or graph["release"] != rid
            or graph["environment"] != "PROD"
            or digest(definition(graph, observed, expected)) != seal
            or config["policy"] != identity.policy
        ):
            raise PermissionError("definition mismatch")
        t = Target("PROD", rid)
        versions = {k: v["version"] for k, v in observed["versions"].items()}
        if endpoint != t.ai + ".MASTER_ORCHESTRATOR!" + versions["MASTER_ORCHESTRATOR"]:
            raise PermissionError("endpoint mismatch")
        if self.attest is not None:
            self.attest(identity, owner, observed)
        permitted = owner["policy"]["scopes"]
        if not set(identity.scopes) <= set(permitted):
            raise PermissionError("scope escalation")
        manifest = serving_manifest(identity, owner, observed, self.delegate)
        return identity, manifest, graph["config"]["as_of"]

    def remove(self, conversation):
        identity, m, _ = self.current()
        self.threads.delete(self.threads.binding(m), conversation)

    async def ask(
        self,
        question,
        *,
        idempotency,
        resource="investigation",
        conversation=None,
        revision=0,
        cancelled=lambda: False,
        timeout=115,
    ):
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question.encode()) > 4000
            or "\x00" in question
        ):
            raise ValueError("request")
        started = monotonic()
        identity, m, as_of = self.current()
        cfg = m["runtime"]
        t = self.threads.begin(
            self.threads.binding(m),
            idempotency,
            conversation,
            revision,
            timeout=timeout,
        )
        try:
            if self.delegate and not self.delegate.permits(resource):
                trace = dict(
                    id=t.request,
                    binding=t.scope,
                    release=m["release"],
                    seal=m["seal"],
                    model=cfg["model"],
                    harness=cfg["harness"],
                    control=cfg["control"],
                    serving=cfg["serving"],
                    status="DENIED",
                    calls=0,
                    path="POLICY",
                    elapsed_ms=round((monotonic() - started) * 1000),
                )
                self.audit(
                    trace,
                    dict(
                        status="DENIED",
                        resource=resource,
                        source="broker-policy",
                        question=digest(question),
                        policy=self.delegate.policy,
                        action="ask",
                        evidence={},
                        citations=[],
                    ),
                )
                raise PermissionError("resource denied")

            def authorized(run, scope):
                return (
                    scope == m
                    and not cancelled()
                    and self.threads.active(t)
                    and resolve_access(run, self.lane, self.operation) == identity
                )

            engine = Investigation(
                Target("PROD", m["release"]),
                m,
                self.session,
                authorized,
                self.reserve,
                model=cfg["model"],
            )
            context = (
                None
                if not t.context
                else dict(
                    principal=identity.principal,
                    role=identity.role,
                    manifest=digest(m),
                    release=m["release"],
                    scope=t.context,
                )
            )
            remaining = timeout - (monotonic() - started)
            if remaining <= 0 or cancelled():
                raise TimeoutError("cancelled")
            result = await engine.ask(
                question, as_of, context=context, timeout=remaining
            )
            timed_out = result.get("status") == "TIMEOUT"
            output = {} if timed_out else present(result, cfg)
            if (
                result.get("manifest") != digest(m)
                or self.current() != (identity, m, as_of)
                or cancelled()
            ):
                raise PermissionError("authorization changed")
            trace = dict(
                id=t.request,
                conversation=t.handle,
                revision=t.revision + 1,
                engine=result["request"],
                binding=t.scope,
                path=result["path"],
                release=m["release"],
                seal=m["seal"],
                model=cfg["model"],
                harness=cfg["harness"],
                control=cfg["control"],
                serving=cfg["serving"],
                elapsed_ms=round((monotonic() - started) * 1000),
                calls=result["calls"],
                status=result["status"],
                evidence=digest(output),
                receipt=digest(result["receipts"]),
            )
            if self.audit is not None:
                self.audit(trace, result)
            if timed_out:
                raise TimeoutError("native deadline")
            with self.session() as final:
                if not authorized(final, m):
                    raise PermissionError("stale release")
            self.threads.finish(
                t, result.get("context") or {}, result["path"], result["status"], trace
            )
            return dict(
                request=t.request,
                conversation=t.handle,
                revision=t.revision + 1,
                release=m["release"],
                **output,
            )
        except BaseException:
            self.threads.fail(t)
            raise
