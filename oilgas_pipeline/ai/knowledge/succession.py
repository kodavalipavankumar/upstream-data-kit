"""The owner's exact private experimental carry-forward. No implicit future approvals."""

from datetime import date
from ai.release.snapshot import digest
from ai.ci.semantic import views

REPLACEMENTS = ("R0007", "R0008")
SOURCE = "5502a2defabed9d68a15cb2017cdaa6a51bbb60a8ae47f7b4e1e4108a1b0ad22"
CORPUS = "143ff022eaddc8ccd2848722ec56efff8672d52a5583f9af4d726a66617734d4"
OWNER = "f01b6bc7d0aa8154876825c4decd566db0c4a79c9de41f426d866cb3a5521abf"
BINDINGS = "9f31cb8a49aa722f2bb60ea4ca73df4deaa849362bc79b32b49977716614b69b"


def approved():
    from ai.knowledge.catalog import seed

    terms, bindings, relations = [seed(s) for s in ("term", "binding", "relationship")]
    if (
        digest([terms, bindings, relations])
        != "1d4d9c00b806286c83f299c8d40894ea6172662e3c98d68b7d012aed5c1775cb"
    ):
        raise PermissionError("seed change requires review")
    reviewed = {}
    for t in terms:
        if t["approval"] == "release-reviewed-v1" and t["approved_release"] == "R0002":
            (binding,) = [b for b in bindings if b["term_id"] == t["term_id"]]
            reviewed[t["term_id"]] = {
                k: v
                for k, v in {**t, **binding}.items()
                if k not in ("approval", "approved_release")
            }
    if len(reviewed) != 11 or digest(reviewed) != BINDINGS:
        raise PermissionError("reviewed term inventory")
    return reviewed


def contract(target, source, corpus, as_of):
    if (
        target.release not in REPLACEMENTS
        or source != SOURCE
        or corpus != CORPUS
        or date.fromisoformat(as_of) < date(2026, 12, 15)
    ):
        raise PermissionError("outside approved knowledge scope")
    from ai.knowledge.catalog import Resolver

    terms = Resolver(target).terms
    if set(terms) != set(approved()):
        raise PermissionError("incomplete resolver")
    return dict(
        origin=OWNER,
        terms=BINDINGS,
        documents=7,
        bindings=11,
        use="private-noncommercial",
        environment=target.env,
        release=target.release,
        corpus=CORPUS,
        snapshot=SOURCE,
        as_of=as_of,
    )


def carry(target, original, entries, as_of):
    binding = contract(target, original["source"], digest(entries), as_of)
    if (
        digest(original) != OWNER
        or original["terms"] != approved()
        or set(original["decisions"]) != {e["doc"] for e in entries}
        or len(entries) != 7
    ):
        raise PermissionError("review drift")
    for decision in original["decisions"].values():
        if decision["status"] != "APPROVED" or date.fromisoformat(
            decision["effective"]
        ) > date.fromisoformat(as_of):
            raise PermissionError("withdrawn or future document")
    return dict(
        original, release=target.release, environment=target.env, authorization=binding
    )


def validate_glossary(rows):
    terms = approved()
    fields = set(next(iter(terms.values())))
    observed = {row["term_id"]: {k: str(row[k]) for k in fields} for row in rows}
    if (
        len(rows) != 11
        or observed != terms
        or any(
            row["approval"] != "release-reviewed-v1"
            or row["approved_release"] != "R0002"
            for row in rows
        )
    ):
        raise PermissionError("deployed glossary drift")


def ontology(target):
    """Portable, immutable mapping for release-scoped knowledge sources."""
    from ai.knowledge.catalog import seed

    terms = approved()
    if target.release not in REPLACEMENTS:
        raise PermissionError("release")
    defs = views(target)
    return dict(
        domain=target.ai,
        authority=OWNER,
        automatic_refresh=False,
        terms=[
            dict(
                t,
                semantic_view=defs[t["logical_resource_id"]]["name"],
                physical_sources=defs[t["logical_resource_id"]]["depends"],
                content_hash=digest(t),
            )
            for t in terms.values()
        ],
        relationships=[
            r
            for r in seed("relationship")
            if r["from_term"] in terms and r["to_term"] in terms
        ],
    )
