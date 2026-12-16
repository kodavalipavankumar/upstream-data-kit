"""Offline curation. A review decision does not modify metric code or serving permissions."""

from dataclasses import dataclass, replace, asdict
from datetime import date
from hashlib import sha256
from pathlib import Path
import csv
import re

import yaml

from ai.ci.semantic import ROOT, views
from ai.release.snapshot import digest, canonical

POLICY = yaml.safe_load(
    (Path(__file__).parent / "retrieval_policies.yaml").read_text(encoding="utf8")
)


@dataclass(frozen=True)
class Revision:
    doc: str
    title: str
    publisher: str
    license: str
    uri: str
    authority: str
    domain: str
    scope: str
    effective: str
    sha256: str
    supersedes: str = ""
    status: str = "DISCOVERED"
    reviewer: str = ""
    decision: str = ""

    @property
    def id(self):
        return digest([self.doc, self.sha256, self.effective, self.supersedes])


@dataclass(frozen=True)
class Chunk:
    revision: str
    location: str
    offset: int
    text: str
    parser: str
    well: str = ""
    report: str = ""
    day: str = ""

    @property
    def id(self):
        return digest(asdict(self))


def register(path, **attrs):
    raw = path.read_bytes()
    if not 0 < len(raw) <= 8_000_000 or path.suffix.lower() not in {".txt", ".pdf"}:
        raise ValueError("Expected complete PDF or UTF-8 text")
    rev = Revision(**attrs, sha256=sha256(raw).hexdigest())
    date.fromisoformat(rev.effective)
    if (
        not all(x.strip() for x in list(asdict(rev).values())[:10])
        or rev.status != "DISCOVERED"
    ):
        raise ValueError("registry")
    if rev.authority not in {"reference", "operational"} or rev.scope not in {
        "operations",
        "completions",
        "knowledge",
    }:
        raise ValueError("scope")
    if (rev.authority == "reference") != (rev.scope == "knowledge"):
        raise ValueError("authority")
    return rev


def parse(rev, path):
    raw = path.read_bytes()
    if rev.status != "DISCOVERED" or sha256(raw).hexdigest() != rev.sha256:
        raise ValueError("stale document")
    if (
        path.suffix.lower() == ".pdf"
        and raw.startswith(b"%PDF-")
        and b"%%EOF" in raw[-2048:]
    ):
        import pypdfium2 as pdf

        with pdf.PdfDocument(raw) as pdf_doc:
            if not 0 < len(pdf_doc) <= 100:
                raise ValueError("page limit")
            pages = [
                (f"page {n + 1}", p.get_textpage().get_text_bounded())
                for n, p in enumerate(pdf_doc)
            ]
    elif path.suffix.lower() == ".txt" and b"\0" not in raw:
        pages = [("text", raw.decode("utf-8-sig"))]
    else:
        raise ValueError("type or truncation")
    size, overlap = POLICY["chunk_words"], POLICY["overlap"]
    if not 0 <= overlap < size:
        raise ValueError("chunk bounds")
    chunks = []
    for location, text in pages:
        spans = list(re.finditer(r"\S+", text))
        if not spans:
            raise ValueError("no text, review OCR")
        for pos in range(0, len(spans), size - overlap):
            start = spans[pos].start()
            end = spans[min(pos + size, len(spans)) - 1].end()
            chunks.append(
                Chunk(
                    rev.id,
                    location,
                    start,
                    text[start:end],
                    f"page-v1/{size}/{overlap}",
                )
            )
            if pos + size >= len(spans):
                break
    return replace(rev, status="PARSED"), chunks


def proposals(chunks):
    for chunk in chunks:
        for match in re.finditer(r"[^.!?\n]+[.!?]?", chunk.text):
            span = match.group()
            for kind, pattern in (
                ("term", r"\b(is|means|measures|are)\b"),
                ("relationship", r"\b(follows|links|describe|relative to)\b"),
                ("rule", r"\b(requires?|only|cannot|must)\b"),
            ):
                if re.search(pattern, span, re.I):
                    yield dict(
                        kind=kind,
                        chunk=chunk.id,
                        span=span,
                        start=match.start(),
                        end=match.end(),
                        extractor="lexical-v1",
                        state="PROPOSED",
                    )


def decide(item, state, reviewer, reason):
    allowed = {
        "PARSED": {"REVIEWED", "QUARANTINED", "REJECTED"},
        "PROPOSED": {"REVIEWED", "REJECTED"},
        "REVIEWED": {"APPROVED", "REJECTED"},
        "APPROVED": {"SUPERSEDED", "REVOKED"},
    }
    current = item.status if isinstance(item, Revision) else item["state"]
    if (
        state not in allowed.get(current, set())
        or not reviewer.strip()
        or not reason.strip()
    ):
        raise ValueError("review required")
    if isinstance(item, Revision):
        return replace(item, status=state, reviewer=reviewer, decision=reason)
    return dict(item, state=state, reviewer=reviewer, decision=reason)


class Corpus:
    """One authorization class per corpus. Check current revocations on every read."""

    def __init__(self, release, scope, inputs, as_of, revoked, historical=False):
        self.release, self.scope, self.revoked = release, scope, revoked
        self.members = {}
        self.chunks = {}
        for revision, chunks in sorted(inputs, key=lambda x: x[0].effective):
            if revision.scope != scope:
                raise PermissionError("mixed ACL")
            if revision.status not in (
                {"APPROVED", "SUPERSEDED"} if historical else {"APPROVED"}
            ):
                continue
            if date.fromisoformat(revision.effective) > as_of:
                continue
            prev = self.members.get(revision.doc)
            if prev and (
                revision.supersedes != prev.id or revision.effective <= prev.effective
            ):
                raise ValueError("ambiguous history")
            if (
                not revision.reviewer
                or not revision.decision
                or not chunks
                or any(
                    c.revision != revision.id or not c.location or not c.text.strip()
                    for c in chunks
                )
            ):
                raise ValueError("unreviewed or mismatched chunks")
            if len({c.id for c in chunks}) != len(chunks):
                raise ValueError("duplicate")
            self.members[revision.doc] = revision
            self.chunks[revision.doc] = tuple(chunks)
        self.manifest = {
            "release": release,
            "scope": scope,
            "as_of": str(as_of),
            "policy": digest(POLICY),
            "revisions": {d: asdict(r) for d, r in self.members.items()},
            "chunks": {d: [c.id for c in cs] for d, cs in self.chunks.items()},
        }
        self.id = digest(self.manifest)

    def authorize(self, release, grants):
        if (
            release != self.release
            or self.scope not in grants
            or self.id in self.revoked
            or any(
                c.id in self.revoked for chunks in self.chunks.values() for c in chunks
            )
            or any(
                {r.id, r.sha256, r.doc} & self.revoked for r in self.members.values()
            )
        ):
            raise PermissionError("corpus unavailable")

    def search(
        self, question, release, grants, *, report="", well="", day="", domain=""
    ):
        self.authorize(release, grants)
        words = set(re.findall(r"\w{3,}", question.casefold()))
        hits = []
        for doc, chunks in self.chunks.items():
            if domain and domain != self.members[doc].domain:
                continue
            for c in chunks:
                if any(
                    a and a != b
                    for a, b in [(report, c.report), (well, c.well), (day, c.day)]
                ):
                    continue
                score = len(words.intersection(re.findall(r"\w+", c.text.casefold())))
                if score:
                    hits.append((-score, c.id, doc, c))
        used = 0
        for _, key, doc, c in sorted(hits)[: POLICY["top_k"]]:
            used += len(c.text.encode())
            if used > POLICY["max_evidence_bytes"]:
                break
            yield {
                "id": key,
                "document": doc,
                "revision": c.revision,
                "location": c.location,
                "hash": self.members[doc].sha256,
                "text": c.text,
                "authority": self.members[doc].authority,
            }

    def cite(self, hit, quote, release, grants, original, reviewed_support):
        self.authorize(release, grants)
        d = hit["document"]
        r = self.members[d]
        chunk = next((c for c in self.chunks[d] if c.id == hit["id"]), None)
        if not chunk or chunk.text != hit["text"] or hit["authority"] != r.authority:
            raise ValueError("unverified passage")
        if (
            r.sha256 != sha256(original).hexdigest()
            or hit["revision"] != r.id
            or hit["location"] != chunk.location
            or hit["hash"] != r.sha256
            or not quote.strip()
            or quote not in chunk.text
            or (chunk.id, quote) not in reviewed_support
        ):
            raise ValueError("unsupported citation")
        return r.title, chunk.location, r.id, quote


def seed(name):
    with (ROOT / f"dbt/seeds/ontology/ont_{name}.csv").open(encoding="utf8") as f:
        return list(csv.DictReader(f))


class Resolver:
    def __init__(self, target, *, lab=False, ontology=None):
        self.target = target
        self.terms = {}
        defs = views(target)
        from ai.knowledge.succession import REPLACEMENTS, approved

        allowed = approved() if target.release in REPLACEMENTS else None
        if ontology is not None:
            if (
                allowed is not None
                or lab
                or ontology["domain"] != target.ai
                or ontology["automatic_refresh"] is not False
                or ontology["format"] != "portable-v1"
            ):
                raise PermissionError("different ontology scope")
            allowed = {r["term_id"]: r for r in ontology["terms"]}
            if not allowed or len(allowed) != len(ontology["terms"]):
                raise PermissionError("ambiguous ontology")
        bindings = seed("binding")
        for term in seed("term"):
            if allowed is not None:
                if term["term_id"] not in allowed:
                    continue
            elif term["status"] != "approved" or (
                not (
                    term["approval"] == "release-reviewed-v1"
                    and (
                        target.env == "DEV"
                        or term.get("approved_release") == target.release
                    )
                )
                and not (
                    target.env == "DEV"
                    and (
                        term["approval"] == "dev-review-v1"
                        or (lab and term["approval"] == "local-design-only")
                    )
                )
            ):
                continue
            key = term["term_id"]
            matches = [b for b in bindings if b["term_id"] == key]
            if len(matches) != 1 or key in self.terms:
                raise ValueError("ambiguous binding")
            b = matches[0]
            view = defs[b["logical_resource_id"]]
            if ontology is not None:
                record = {**term, **b}
                if term["status"] != "approved" or allowed[key] != dict(
                    record,
                    semantic_view=view["name"],
                    physical_sources=view["depends"],
                    content_hash=digest(record),
                ):
                    raise PermissionError("ontology drift")
            if not re.search(
                r"(?im)^\s*\w+\." + re.escape(b["field"]) + r"\s+AS ", view["ddl"]
            ):
                raise ValueError(key)
            self.terms[key] = dict(
                term,
                **{k: v for k, v in b.items() if k != "term_id"},
                view=view["name"],
            )
        if ontology is not None and self.terms.keys() != allowed.keys():
            raise PermissionError("unknown reviewed term")

    def packet(self, phrases, domain, grants, as_of):
        if not 1 <= len(phrases) <= POLICY["max_terms"]:
            raise ValueError("term cap")
        result = []
        if not isinstance(phrases, (list, tuple)) or any(
            not isinstance(p, str) or not p.strip() for p in phrases
        ):
            raise ValueError("invalid phrase")
        for phrase in phrases:
            matches = [
                x
                for x in self.terms.values()
                if x["domain"] == domain
                and date.fromisoformat(x["effective_date"]) <= as_of
                and phrase.strip().casefold()
                in {
                    s.casefold()
                    for s in [x["term_id"], x["label"], *x["synonyms"].split("|")]
                }
            ]
            if len(matches) != 1:
                raise ValueError("clarify term")
            t = matches[0]
            if any(x["term_id"] == t["term_id"] for x in result):
                raise ValueError("duplicate term")
            if t["role_scope"] not in grants:
                raise PermissionError("role")
            result.append(
                {
                    k: t[k]
                    for k in (
                        "term_id",
                        "definition",
                        "revision",
                        "view",
                        "field",
                        "units",
                        "grain",
                        "source",
                    )
                }
            )
        payload = {"release": self.target.release, "domain": domain, "bindings": result}
        if len(canonical(payload)) > POLICY["max_context_bytes"]:
            raise ValueError("context cap")
        return payload
