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


def validate(e, manifest, name, observed):
    if (
        not isinstance(e, Evidence)
        or e.status not in STATUSES
        or e.claim not in {"measurement", "observation", "reference", "hypothesis"}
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


def plan(question):
    q = question.casefold()
    if (
        re.search(r"\b(quote|cite)\b", q)
        and "report" in q
        and not re.search(r"\b(interruption|hours|npt|total)\b", q)
    ):
        return {"DOCUMENTS_AGENT": "Quote matching authorized reports"}
    if re.search(r"\bstages?\b", q) and re.search(r"\b(water|gallons?)\b", q):
        return {
            "FRACFOCUS_AGENT": "Find disclosure water, API and job dates",
            "HFTS2_AGENT": "Find distinct mapped stages, API and start window",
        }
    selected = {}
    for pattern, agent in [
        (r"volve|drill|interruption|npt|oil production", "VOLVE_AGENT"),
        (r"fracfocus|disclosure|supplier", "FRACFOCUS_AGENT"),
        (r"hfts|stage|brittleness", "HFTS2_AGENT"),
    ]:
        if re.search(pattern, q):
            selected[agent] = "Answer the part within your domain"
    if not selected:
        if re.search("manual|glossary|definition|what is", q):
            selected["KNOWLEDGE_AGENT"] = "Give reviewed reference evidence"
        elif re.search("quote|report", q):
            selected["DOCUMENTS_AGENT"] = "Quote matching authorized reports"
    return selected


async def answer(
    question,
    manifest,
    grants,
    call,
    observed,
    *,
    packet=None,
    bridge=None,
    timeout=60,
    max_calls=5,
):
    if (
        not 0 < timeout <= 120
        or not 1 <= max_calls <= 5
        or len(question.encode()) > 4000
    ):
        raise ValueError("request limits")
    jobs = plan(question)
    if (
        not jobs
        or (
            re.search(r"\b(performance|efficiency|productivity)\b", question, re.I)
            and not packet
            and not re.search(r"\b(hours|rate|volume|ROP|Sm3)\b", question, re.I)
        )
        or (re.search(r"\bnpt\b", question, re.I) and not packet)
    ):
        return {"status": "AMBIGUOUS", "trace": []}
    if packet:
        if (
            packet["release"] != manifest["release"]
            or digest(packet) not in manifest["approved_packets"]
        ):
            raise ValueError("unapproved context")
        question += "\nApproved measurement context " + canonical(packet).decode()
    trace = []
    start = monotonic()
    request = uuid4().hex
    seen = set()
    calls = 0

    async def invoke(name, task):
        nonlocal calls
        sub = uuid4().hex
        if name not in ALLOWED & grants or name not in manifest["versions"]:
            trace.append(dict(request=request, sub=sub, agent=name, status="DENIED"))
            return "DENIED", None
        for attempt in range(2):
            remaining = timeout - (monotonic() - start)
            if remaining <= 0 or calls >= max_calls:
                return "TIMEOUT", None
            calls += 1
            entry = {
                "request": request,
                "sub": sub,
                "agent": name,
                "attempt": attempt,
                "version": manifest["versions"][name],
                "tokens": None,
                "credits": None,
                "release": manifest["release"],
                "input_hash": digest(task),
                "packet": digest(packet) if packet else None,
            }
            t = monotonic()
            value = None
            try:
                raw = await asyncio.wait_for(call(name, task, sub), remaining)
                verified = validate(raw, manifest, name, observed)
                if verified.query in seen:
                    raise ValueError("duplicate")
                seen.add(verified.query)
                status = verified.status
                if status == "OK":
                    value = verified
                    entry.update(
                        query=verified.query, source_digest=digest(verified.sources)
                    )
            except PermissionError:
                status = "DENIED"
            except TimeoutError:
                status = "TIMEOUT"
            except (ValueError, KeyError, TypeError, ConnectionError, RuntimeError):
                status = "ERROR"
            entry.update(status=status, seconds=monotonic() - t)
            trace.append(entry)
            if status != "TIMEOUT" or attempt or monotonic() - start + 0.05 >= timeout:
                return status, value
            await asyncio.sleep(0.05)

    mixed = {
        "FRACFOCUS_AGENT",
        "HFTS2_AGENT",
    } <= jobs.keys() and re.search(r"\b(water|gallons?)\b", question, re.I)
    if mixed and re.search(r"why|factor|mechanism|engineering context", question, re.I):
        jobs["KNOWLEDGE_AGENT"] = (
            "General engineering context only. Do not infer a cause"
        )
    results = await asyncio.gather(
        *(invoke(k, v + ". " + question) for k, v in jobs.items())
    )
    valid = {k: e for k, (s, e) in zip(jobs, results) if e}
    failures = [s for s, e in results if not e]
    synthesis = {}
    if mixed:
        if {"FRACFOCUS_AGENT", "HFTS2_AGENT"} <= valid.keys() and bridge:
            job, stages = valid["FRACFOCUS_AGENT"], valid["HFTS2_AGENT"]
            try:
                synthesis = reconcile(job, stages, bridge(job.well, job.filing))
            except (ValueError, KeyError, TypeError):
                failures.append("AMBIGUOUS")
        elif not failures:
            failures.append("NO_DATA")
    elif "VOLVE_AGENT" in valid and re.search(
        r"why|quote|evidence|explain", question, re.I
    ):
        m = valid["VOLVE_AGENT"]
        s, e = await invoke(
            "DOCUMENTS_AGENT",
            "Only these report IDs and well "
            + canonical([m.sources, m.well, m.period]).decode(),
        )
        if (
            e
            and m.well
            and m.period
            and e.claim == "observation"
            and e.well == m.well
            and e.period == m.period
            and set(e.sources) <= set(m.sources)
        ):
            valid["DOCUMENTS_AGENT"] = e
        else:
            failures.append(s if not e else "ERROR")
    return {
        "status": ("PARTIAL" if valid else failures[0]) if failures else "OK",
        "evidence": valid,
        "synthesis": synthesis,
        "trace": trace,
        "calls": calls,
        "retrieval": "requested"
        if any(t["agent"] in ("DOCUMENTS_AGENT", "KNOWLEDGE_AGENT") for t in trace)
        else "no reference call",
    }
