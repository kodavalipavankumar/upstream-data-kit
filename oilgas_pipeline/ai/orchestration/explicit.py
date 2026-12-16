"""Bounded calls to pinned agents. Tool evidence must come from a trusted result adapter."""

import asyncio
from dataclasses import dataclass
from datetime import date
import math
import re
from time import monotonic
from uuid import uuid4

from ai.release.snapshot import digest, canonical

ALLOWED = {
    "HFTS2_AGENT",
    "VOLVE_AGENT",
    "FRACFOCUS_AGENT",
    "KNOWLEDGE_AGENT",
    "CROSS_DOMAIN_AGENT",
    "DOCUMENTS_AGENT",
}
STATUSES = {"OK", "PARTIAL", "AMBIGUOUS", "NO_DATA", "DENIED", "TIMEOUT", "ERROR"}


@dataclass(frozen=True)
class Session:
    id: int
    parent: int
    principal: str
    environment: str
    release: str
    expiry: float

    def check(self, user, target, authorized):
        if (
            not authorized
            or self.expiry <= monotonic()
            or (self.principal, self.environment, self.release)
            != (user, target.env, target.release)
        ):
            raise PermissionError("Start a new conversation")


@dataclass(frozen=True)
class Evidence:
    release: str
    data: str
    corpus: str
    agent: str
    version: str
    query: str
    metric: str
    value: float | None
    unit: str
    grain: str
    well: str
    period: tuple
    sources: tuple
    coverage: str
    claim: str
    status: str = "OK"
    filing: str = ""
    limitations: tuple = ()
    citations: tuple = ()


def validate(e, manifest, name, observed):
    if (
        not isinstance(e, Evidence)
        or e.status not in STATUSES
        or e.claim
        not in {
            "measurement",
            "observation",
            "reference",
            "hypothesis",
            "association",
            "definition",
        }
    ):
        raise ValueError("bad envelope")
    if (e.release, e.data, e.corpus, e.agent, e.version) != (
        manifest["release"],
        manifest["data"],
        manifest["corpus"],
        manifest["namespace"] + "." + name,
        manifest["versions"][name],
    ):
        raise ValueError("mixed release")
    if e.version == "VERSION$1" or not re.fullmatch(r"VERSION\$[1-9]\d*", e.version):
        raise ValueError("unpinned version")
    if not e.query or observed(e.query) != e or len(str(e)) > 6000:
        raise ValueError("unverified output")
    if e.status == "OK" and name in {"KNOWLEDGE_AGENT", "DOCUMENTS_AGENT"}:
        expected = "reference" if name == "KNOWLEDGE_AGENT" else "observation"
        if e.claim != expected:
            raise ValueError("wrong evidence authority")
    if e.status == "OK" and (
        not isinstance(e.sources, tuple)
        or not e.sources
        or any(not isinstance(s, str) or not s.strip() for s in e.sources)
        or len(set(e.sources)) != len(e.sources)
        or not e.coverage
        or (
            e.claim == "measurement"
            and (
                type(e.value) not in (int, float)
                or not math.isfinite(e.value)
                or not e.unit
                or not e.grain
            )
        )
    ):
        raise ValueError("missing evidence")
    return e


def reconcile(job, stage, match):
    if (job.release, job.data, job.corpus) != (stage.release, stage.data, stage.corpus):
        raise ValueError("snapshot")
    if (
        job.status,
        stage.status,
        job.metric,
        stage.metric,
        job.unit,
        stage.unit,
        job.grain,
        stage.grain,
    ) != (
        "OK",
        "OK",
        "water_gal",
        "mapped_stage_count",
        "US gal",
        "stages",
        "disclosure",
        "monitored well",
    ):
        raise ValueError("incompatible")
    if (
        job.claim != "measurement"
        or stage.claim != "measurement"
        or stage.coverage != "complete"
        or not job.well
        or not job.filing
        or job.coverage != "complete"
        or job.well != stage.well
        or not re.fullmatch(r"API:[0-9]{10}", job.well)
    ):
        raise ValueError("identity")
    start, end = map(date.fromisoformat, job.period)
    first, last = map(date.fromisoformat, stage.period)
    if not (
        start <= first <= last <= end
        and job.value >= 0
        and stage.value > 0
        and int(stage.value) == stage.value
    ):
        raise ValueError("period or denominator")
    if (
        match["match_status"],
        match["well_key"],
        match["disclosure_id"],
        match["mapped_stages"],
        match["total_base_water_volume_gal"],
    ) != ("MATCHED", job.well, job.filing, stage.value, job.value):
        raise ValueError("bridge conflict")
    return {
        "estimate": job.value / stage.value,
        "unit": "US gal/mapped stage",
        "refs": job.sources + stage.sources,
        "limitation": "Calendar and identity proxy only. Pumped volume, peer rank and causes are unverified.",
    }


async def answer(
    question,
    manifest,
    grants,
    call,
    observed,
    *,
    planner,
    packet=None,
    bridge=None,
    timeout=60,
    max_calls=5,
    context=None,
):
    """Run a validated DAG. Each call must use an independent restricted session."""
    from ai.orchestration.planning import validate_plan

    if (
        not 0 < timeout <= 120
        or type(max_calls) is not int
        or not 1 <= max_calls <= 5
        or not isinstance(question, str)
        or not question.strip()
        or len(question.encode()) > 4000
    ):
        raise ValueError("request limits")
    if packet and (
        packet["release"] != manifest["release"]
        or digest(packet) not in manifest["approved_packets"]
    ):
        raise ValueError("unapproved context")
    request = uuid4().hex
    names = ALLOWED & set(grants) & set(manifest["versions"])
    start = monotonic()
    trace = []
    plans = []
    calls = 0
    seen = set()
    valid = {}
    failures = []
    synthesis = {}

    def finish(status):
        return dict(
            request=request,
            status=status,
            calls=calls,
            trace=trace,
            plans=plans,
            evidence=valid,
            synthesis=synthesis,
            retrieval="requested"
            if any(t["agent"] in {"DOCUMENTS_AGENT", "KNOWLEDGE_AGENT"} for t in trace)
            else "no reference call",
        )

    if not names:
        return finish("DENIED")
    if context:
        if (
            context["release"] != manifest["release"]
            or context["principal"] != manifest["principal"]
            or context["manifest"] != digest(manifest)
            or len(canonical(context)) > 4000
        ):
            raise PermissionError("foreign context")
        question = canonical(dict(turn=question, previous=context["scope"])).decode()

    def remaining():
        return timeout - (monotonic() - start)

    async def invoke(task, predecessors):
        nonlocal calls
        name = task.agent
        if name not in grants or name not in names:
            return "DENIED", None
        text = task.objective + "\nRequest " + question
        selected = None
        if packet:
            from ai.ci.render import read

            views = read("agents/registry.yaml")[name]["views"]
            from ai.ci.semantic import Target, views as definitions

            env = "PROD" if "_PROD." in manifest["namespace"] else "DEV"
            resources = definitions(Target(env, manifest["release"]))
            allowed = {resources[k]["name"] for k in views}
            terms = [b for b in packet["bindings"] if b["view"] in allowed]
            if terms:
                selected = dict(packet, bindings=terms)
        if selected:
            text += "\nApproved measurement context " + canonical(selected).decode()
        if predecessors:
            facts = [
                dict(
                    query=e.query,
                    metric=e.metric,
                    entity=e.well,
                    period=e.period,
                    sources=e.sources,
                    claim=e.claim,
                    unit=e.unit,
                    value=e.value,
                    coverage=e.coverage,
                )
                for e in predecessors
            ]
            text += "\nValidated inputs " + canonical(facts).decode()
        if len(text.encode()) > 12000:
            return "ERROR", None
        for attempt in range(1 + (task.retry == "once_on_timeout")):
            if remaining() <= 0 or calls >= max_calls:
                return "TIMEOUT", None
            calls += 1
            sub = uuid4().hex
            entry = dict(
                request=request,
                sub=sub,
                task=task.id,
                agent=name,
                attempt=attempt,
                version=manifest["versions"][name],
                tokens=None,
                credits=None,
                release=manifest["release"],
                input_hash=digest(text),
                packet=digest(selected) if selected else None,
            )
            t = monotonic()
            value = None
            try:
                raw = await asyncio.wait_for(call(name, text, sub), remaining())
                verified = validate(raw, manifest, name, observed)
                if verified.query in seen:
                    raise ValueError("replayed response")
                seen.add(verified.query)
                status = verified.status
                if status == "OK":
                    if verified.claim != task.evidence:
                        raise ValueError("wrong evidence class")
                    if name == "DOCUMENTS_AGENT" and predecessors:
                        if not any(
                            e.well
                            and e.period
                            and e.well == verified.well
                            and e.period == verified.period
                            and set(verified.sources) <= set(e.sources)
                            for e in predecessors
                        ):
                            raise ValueError("unrelated citation")
                    value = verified
                    entry.update(query=value.query, source_digest=digest(value.sources))
            except PermissionError:
                status = "DENIED"
            except TimeoutError:
                status = "TIMEOUT"
                entry["cancellation"] = "unconfirmed"
            except (ValueError, KeyError, TypeError, ConnectionError, RuntimeError):
                status = "ERROR"
            entry.update(status=status, seconds=monotonic() - t)
            trace.append(entry)
            if status != "TIMEOUT":
                return status, value
        return "TIMEOUT", None

    previous = None
    for round_number in range(2):
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(
                    planner,
                    request,
                    question,
                    names,
                    max_calls - calls,
                    packet,
                    previous,
                ),
                remaining(),
            )
            plan = validate_plan(
                raw, request, names, max_calls - calls, binding=bool(packet)
            )
        except TimeoutError:
            return finish("TIMEOUT")
        except (RuntimeError, ConnectionError, ValueError, KeyError, TypeError):
            return finish("ERROR")
        plans.append(digest(raw))
        if plan.decision != "execute":
            return finish(
                "PARTIAL"
                if valid
                else ("AMBIGUOUS" if plan.decision == "clarify" else "NO_DATA")
            )
        pending = {t.id: t for t in plan.tasks}
        completed = {}
        while pending:
            ready = [
                t for t in pending.values() if set(t.dependencies) <= completed.keys()
            ]
            batch = []
            for t in ready:
                del pending[t.id]
                upstream = [completed[d] for d in t.dependencies]
                present = [e for status, e in upstream if e]
                missing = any(
                    s in {"NO_DATA", "AMBIGUOUS", "PARTIAL"} for s, e in upstream
                )
                if (
                    any(s in {"DENIED", "SKIPPED"} for s, e in upstream)
                    or (t.condition == "on_success" and len(present) != len(upstream))
                    or (t.condition == "on_missing" and not missing)
                ):
                    completed[t.id] = ("SKIPPED", None)
                else:
                    batch.append((t, present))
            results = await asyncio.gather(*(invoke(t, p) for t, p in batch))
            if any(status == "DENIED" for status, _ in results):
                valid.clear()
                synthesis.clear()
                return finish("DENIED")
            for (t, _), (s, e) in zip(batch, results):
                completed[t.id] = (s, e)
                if e:
                    key = (
                        t.agent
                        if t.agent not in valid
                        else f"{t.agent}/{round_number}/{t.id}"
                    )
                    valid[key] = e
                else:
                    failures.append(s)
            if failures and plan.termination == "first_failure":
                break
        if (
            round_number
            or not failures
            or set(failures) - {"NO_DATA", "PARTIAL"}
            or calls >= max_calls
            or remaining() <= 0
            or plan.termination == "first_failure"
        ):
            break
        previous = [
            dict(agent=i["agent"], task=i["task"], status=i["status"]) for i in trace
        ]
    if plan.synthesis == "mapped_water_proxy":
        try:
            (job,) = [
                e
                for e in valid.values()
                if e.metric == "water_gal" and e.agent.endswith(".FRACFOCUS_AGENT")
            ]
            (stages,) = [
                e
                for e in valid.values()
                if e.metric == "mapped_stage_count" and e.agent.endswith(".HFTS2_AGENT")
            ]
            if not bridge:
                raise ValueError("missing bridge")
            synthesis.update(reconcile(job, stages, bridge(job.well, job.filing)))
        except (ValueError, KeyError, TypeError):
            failures.append("NO_DATA")
    elif plan.synthesis == "compare":
        groups = {}
        for e in valid.values():
            if e.claim == "measurement":
                k = (e.metric, e.unit, e.grain, e.period, e.coverage)
                groups.setdefault(k, []).append(e)
        synthesis["groups"] = [
            dict(
                metric=k[0],
                unit=k[1],
                grain=k[2],
                period=k[3],
                coverage=k[4],
                queries=[e.query for e in g],
            )
            for k, g in groups.items()
        ]
        if (
            len(groups) != 1
            or len(valid) < 2
            or any(e.coverage != "complete" for e in valid.values())
        ):
            failures.append("PARTIAL")
    # Never silently select one of two disagreeing observations.
    facts = {}
    for e in valid.values():
        if e.claim == "measurement":
            key = (e.metric, e.unit, e.grain, e.well, e.period, e.filing)
            if key in facts and facts[key] != e.value:
                failures.append("AMBIGUOUS")
                synthesis.clear()
                synthesis["conflict"] = True
            facts[key] = e.value
    if not valid:
        return finish(failures[0] if failures else "NO_DATA")
    return finish("PARTIAL" if failures else "OK")
