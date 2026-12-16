"""Application boundary. A consumer supplies a question and an opaque conversation handle only."""

from dataclasses import dataclass
from threading import Lock
from time import monotonic
from uuid import uuid4

from ai.ci.semantic import Target
from ai.control_plane.deploy import route
from ai.control_plane.evidence import definition
from ai.orchestration.investigation import Investigation
from ai.release.snapshot import digest


@dataclass(frozen=True)
class Turn:
    principal: str
    role: str
    route: tuple
    evidence: str
    scope: str
    expires: float
    number: int


class Consumer:
    """Trusted adapters load and inspect a sealed graph by digest, using independent validator credentials."""

    def __init__(self, session, load, inspect, reserve, *, lifetime=600):
        self.session, self.load, self.inspect, self.reserve = (
            session,
            load,
            inspect,
            reserve,
        )
        self.lifetime = lifetime
        self.turns = {}
        self.lock = Lock()

    async def ask(self, question, conversation=None):
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question.encode()) > 4000
        ):
            raise ValueError("request")
        with self.session() as caller:
            pinned = route(caller)
            if not pinned or pinned[0] in ("R0001", "R0002"):
                raise PermissionError("no qualified route")
            principal, role = caller.sql(
                "select current_user(),current_role()"
            ).fetchone()
            if not principal or role != "OILGAS_PROD_CONSUMER":
                raise PermissionError("consumer role")
        rid, seal, endpoint = pinned
        target = Target("PROD", rid)
        graph, expected = self.load(seal)
        if graph["release"] != rid or graph["environment"] != "PROD":
            raise PermissionError("candidate drift")
        observed = self.inspect(graph)
        if digest(definition(graph, observed, expected)) != seal:
            raise PermissionError("dependency mismatch")
        versions = {k: v["version"] for k, v in observed["versions"].items()}
        if (
            endpoint
            != target.ai + ".MASTER_ORCHESTRATOR!" + versions["MASTER_ORCHESTRATOR"]
        ):
            raise PermissionError("master drift")
        manifest = dict(
            namespace=target.ai,
            release=rid,
            principal=principal,
            role=role,
            seal=seal,
            data=graph["config"]["source_snapshot"],
            corpus=graph["corpus"],
            versions=versions,
            scopes=["structured"],
            grants=digest(observed["grants"]),
        )
        context = None
        previous = None
        if conversation is not None:
            with self.lock:
                previous = self.turns.get(conversation)
            if (
                previous is None
                or previous.expires <= monotonic()
                or previous.principal != principal
                or previous.role != role
                or previous.route != pinned
            ):
                raise PermissionError("new conversation required")
            context = dict(
                principal=principal,
                role=role,
                manifest=digest(manifest),
                release=rid,
                scope=previous.scope,
            )

        def authorized(run, scope):
            return scope == manifest and route(run) == pinned

        engine = Investigation(target, manifest, self.session, authorized, self.reserve)
        result = await engine.ask(question, graph["config"]["as_of"], context=context)
        if (
            result["status"] == "DENIED"
            or digest(definition(graph, self.inspect(graph), expected)) != seal
        ):
            raise PermissionError("authorization or definition changed")
        with self.session() as final:
            engine.check(final)
        key = conversation or uuid4().hex
        number = previous.number + 1 if previous else 1
        with self.lock:
            if self.turns.get(key) is not previous:
                raise PermissionError("stale conversation turn")
            now = monotonic()
            if previous and previous.expires <= now:
                raise PermissionError("expired conversation")
            self.turns = {i: t for i, t in self.turns.items() if t.expires > now}
            self.turns[key] = Turn(
                principal,
                role,
                pinned,
                digest(result["evidence"]),
                question,
                now + self.lifetime,
                number,
            )
        # Receipts and prompt context stay server-side.
        return dict(
            request=result["request"],
            conversation=key,
            turn=number,
            release=rid,
            status=result["status"],
            evidence=result["evidence"],
            synthesis=result.get("synthesis", {}),
        )
