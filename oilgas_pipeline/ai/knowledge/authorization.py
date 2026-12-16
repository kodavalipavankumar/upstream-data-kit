"""Detached human approval for one immutable, private candidate.

Input is JSON containing environment, release, commit, source, as_of, expires,
owner, documents, decisions and term_ids. 'prepare' emits the exact canonical
bytes for an independent reviewer to sign, never an approval. The protected
review channel supplies {statement, signature}, the Ed25519 verification key
and the approved canonical envelope SHA256 separately. Withdraw the pinned
digest to revoke. No signature, reviewer identities or originals are deployed.
"""

import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ai.ci.render import read
from ai.ci.semantic import Target, views
from ai.knowledge.catalog import Resolver, seed
from ai.release.snapshot import canonical, digest


def future(target):
    # R0001–R0008 include disqualified, abandoned and owner-sealed namespaces.
    if (
        int(target.release[1:]) <= 8
        or f"R{int(target.release[1:]):04}" != target.release
    ):
        raise PermissionError("immutable or aliased historical namespace")


def _date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("noncanonical review date")
    return parsed


def _text(values):
    return all(isinstance(v, str) and v.strip() and v == v.strip() for v in values)


def ontology(target, term_ids, as_of):
    """Rebuild portable bindings from pinned seeds and canonical semantic DDL."""
    keys = sorted(set(term_ids))
    if (
        not keys
        or len(keys) != len(term_ids)
        or any(not re.fullmatch("[a-z][a-z0-9_]*", k) for k in keys)
    ):
        raise ValueError("invalid selection")
    terms, bindings, relations = [seed(k) for k in ("term", "binding", "relationship")]
    definitions = views(target)
    rows = []
    for key in keys:
        (term,) = [t for t in terms if t["term_id"] == key]
        (binding,) = [t for t in bindings if t["term_id"] == key]
        record = {**term, **binding}
        if (
            not _text(record.values())
            or term["status"] != "approved"
            or not re.fullmatch(r"release-reviewed-v[1-9]\d*", term["approval"])
            or not re.fullmatch(r"R\d{4,10}", term["approved_release"])
            or _date(term["effective_date"]) > as_of
            or not re.fullmatch(r"[1-9]\d*", term["revision"])
            or binding["role_scope"] != "structured"
        ):
            raise PermissionError("unreviewed term or binding")
        view = definitions[binding["logical_resource_id"]]
        rows.append(
            dict(
                record,
                semantic_view=view["name"],
                physical_sources=view["depends"],
                content_hash=digest(record),
            )
        )
    relationships = sorted(
        (r for r in relations if r["from_term"] in keys and r["to_term"] in keys),
        key=canonical,
    )
    if any(not _text(r.values()) for r in relationships) or len(
        {canonical(r) for r in relationships}
    ) != len(relationships):
        raise ValueError("invalid relationship")
    result = dict(
        domain=target.ai,
        terms=rows,
        relationships=relationships,
        automatic_refresh=False,
        format="portable-v1",
    )
    Resolver(target, ontology=result)
    return result


def prepare(
    *,
    environment,
    release,
    commit,
    source,
    as_of,
    expires,
    owner,
    documents,
    decisions,
    term_ids,
):
    target = Target(environment, release)
    future(target)
    effective = _date(as_of)
    if (
        not _text([owner])
        or not re.fullmatch("[0-9a-f]{40}", commit)
        or not re.fullmatch("[0-9a-f]{64}", source)
        or _date(expires) < effective
    ):
        raise ValueError("invalid scope or review window")
    scopes = set(read("search/service_registry.yaml"))
    if (
        not isinstance(documents, list)
        or len(documents) != len(decisions)
        or set(decisions) != {row["doc"] for row in documents}
        or len({row["revision"] for row in documents}) != len(documents)
        or len({row["address"] for row in documents}) != len(documents)
        or {row["scope"] for row in documents} != scopes
    ):
        raise ValueError("missing, duplicate or unexpected corpus member")
    for row in documents:
        h = row["content_hash"]
        decision = decisions[row["doc"]]
        if (
            set(row)
            != {
                "doc",
                "scope",
                "revision",
                "content_hash",
                "address",
                "domain",
                "title",
            }
            or set(decision)
            != {
                "status",
                "reviewer",
                "title",
                "publisher",
                "license",
                "reason",
                "effective",
            }
            or not _text(decision.values())
            or not _text([row["doc"], row["revision"], row["domain"]])
            or not re.fullmatch("[a-f0-9]{64}", h)
            or not re.fullmatch(h + r"/[a-zA-Z0-9_-][\w.-]*", row["address"], re.ASCII)
            or row["title"]
            != (decision["title"] if row["scope"] == "knowledge" else None)
            or decision["status"] != "APPROVED"
            or _date(decision["effective"]) > effective
        ):
            raise PermissionError("invalid or withdrawn revision")
    ordered = sorted(documents, key=lambda r: (r["scope"] == "knowledge", r["doc"]))
    return dict(
        format="oilgas-review-v1",
        use="private-noncommercial",
        owner=owner,
        environment=environment,
        release=release,
        commit=commit,
        source=source,
        as_of=as_of,
        expires=expires,
        documents=ordered,
        corpus=digest(ordered),
        decisions=decisions,
        ontology=ontology(target, term_ids, effective),
    )


def verify(envelope, key, approved, target, *, source, as_of, commit, corpus):
    """Signing and authorization are distinct. The active allowlist is a single digest."""
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"statement", "signature"}
        or digest(envelope) != approved
        or not re.fullmatch("[a-f0-9]{64}", key)
        or not re.fullmatch("[a-f0-9]{128}", envelope["signature"])
    ):
        raise PermissionError("unknown or revoked review")
    s = envelope["statement"]
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(envelope["signature"]), canonical(s)
        )
    except InvalidSignature as exc:
        raise PermissionError("review signature") from exc
    today = datetime.now(timezone.utc).date()
    if not _date(as_of) <= today <= _date(s["expires"]):
        raise PermissionError("inactive review")
    expected = prepare(
        environment=target.env,
        release=target.release,
        commit=commit,
        source=source,
        as_of=as_of,
        expires=s["expires"],
        owner=s["owner"],
        documents=s["documents"],
        decisions=s["decisions"],
        term_ids=[row["term_id"] for row in s["ontology"]["terms"]],
    )
    if canonical(expected) != canonical(s) or corpus != s["corpus"]:
        raise PermissionError("binding, corpus or release review drift")
    return expected


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("ambiguous review")
    return result


def from_environment(target, *, source, as_of, commit, corpus, env=None):
    e = os.environ if env is None else env
    raw, path = e.get("OILGAS_REVIEW_JSON"), e.get("OILGAS_REVIEW_FILE")
    if bool(raw) == bool(path):
        raise PermissionError("one protected review required")
    envelope = json.loads(raw or Path(path).read_bytes(), object_pairs_hook=_unique)
    statement = verify(
        envelope,
        e.get("OILGAS_REVIEW_KEY", ""),
        e.get("OILGAS_REVIEW_DIGEST", ""),
        target,
        source=source,
        as_of=as_of,
        commit=commit,
        corpus=corpus,
    )
    return statement, dict(
        authority=digest(envelope),
        owner=digest(statement["owner"]),
        decisions=digest(statement["decisions"]),
        ontology=digest(statement["ontology"]),
        revisions=sorted(digest(r) for r in statement["documents"]),
        **{
            k: statement[k]
            for k in (
                "format",
                "use",
                "release",
                "environment",
                "commit",
                "source",
                "corpus",
                "as_of",
                "expires",
            )
        },
    )


def for_manifest(manifest, *, env=None):
    s, policy = from_environment(
        Target(manifest["environment"], manifest["release"]),
        source=manifest["source"],
        as_of=manifest["config"]["as_of"],
        commit=manifest["commit"],
        corpus=manifest["corpus"],
        env=env,
    )
    if (
        manifest["config"]["review_digest"] != policy["authority"]
        or manifest["rendered"]["knowledge/authorization.json"] != digest(policy)
        or manifest["rendered"]["knowledge/ontology.json"] != digest(s["ontology"])
    ):
        raise PermissionError("knowledge metadata drift")
    return s


def validate_glossary(rows, mapping):
    expected = [
        {
            k: v
            for k, v in t.items()
            if k not in ("semantic_view", "physical_sources", "content_hash")
        }
        for t in mapping["terms"]
    ]
    observed = [{k: str(v) for k, v in t.items()} for t in rows]
    if sorted(observed, key=canonical) != sorted(expected, key=canonical):
        raise PermissionError("published glossary drift")


def export(manifest):
    """Plain text for a reviewed CoCo import. Never create or approve a native draft."""
    statement = for_manifest(manifest)
    mapping = statement["ontology"]
    lines = [
        f"Private ontology review for {mapping['domain']}",
        f"Reviewed revision {digest(mapping)}",
        f"Source snapshot {statement['source']}",
        f"Corpus {statement['corpus']}",
        f"Valid from {statement['as_of']} through {statement['expires']} UTC",
        "Use only the listed semantic views and physical sources for this release.",
        "Keep automatic refresh and automatic draft publication disabled.",
        "Review every proposed definition, field binding and relationship independently.",
        "The portable resolver remains authoritative until native support and immutable binding are verified.",
    ]
    for label, rows in (
        ("Concepts and field bindings", mapping["terms"]),
        ("Relationships", mapping["relationships"]),
    ):
        lines.extend(["", label])
        lines.extend(canonical(row).decode() for row in rows)
    return ("\n".join(lines) + "\n").encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "verify", "export"])
    parser.add_argument(
        "inputs",
        type=Path,
        help="candidate.json for export, private review inputs otherwise",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    payload = json.loads(args.inputs.read_bytes(), object_pairs_hook=_unique)
    if args.action == "export":
        if not args.output:
            parser.error("export requires private --output")
        report = export(payload)
        with args.output.open("xb") as out:
            out.write(report)
        print(
            json.dumps(
                dict(
                    action="portable-review",
                    ontology=payload["rendered"]["knowledge/ontology.json"],
                )
            )
        )
        return
    s = prepare(**payload)
    if args.action == "prepare":
        if not args.output:
            parser.error("prepare requires private --output")
        with args.output.open("xb") as out:
            out.write(canonical(s))
    else:
        approved, _ = from_environment(
            Target(s["environment"], s["release"]),
            source=s["source"],
            as_of=s["as_of"],
            commit=s["commit"],
            corpus=s["corpus"],
        )
        if s != approved:
            raise PermissionError("different decisions")
    print(json.dumps(dict(statement=digest(s), corpus=s["corpus"], action=args.action)))


if __name__ == "__main__":
    main()
