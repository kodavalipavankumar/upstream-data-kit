"""Bounded DEV lab corpus. Existing originals stay out of the source distribution."""

from hashlib import sha256
from pathlib import Path
import json
import os
import tempfile
from ai.release.snapshot import digest, sha, canonical, OUTPUT
from ops.session import OUT

NOTES = {
    "depth": (
        "drilling",
        "Reported drilling depths",
        "Measured depth follows the borehole path. True vertical depth is measured vertically from the report datum. Keep the reported datum and units. Missing depth does not mean zero.",
    ),
    "interruption": (
        "drilling",
        "Interruption classification",
        "In the Volve lab, reported interruption hours sum time coded as interruption. This measure does not cover every possible definition of nonproductive time. Ask which definition applies before treating NPT as reported interruption.",
    ),
    "volume": (
        "completions",
        "Mapped water proxy",
        "The cross-domain proxy divides job-level disclosed base water in US gallons by distinct mapped stages only after identity and calendar checks. It cannot establish per-stage pumped volumes or treatment identity.",
    ),
}
ORIGINALS = {
    "0058e7b612e36e7d": "operations",
    "012edb8b49f13e17": "operations",
    "30196d093057b3e7": "operations",
    "6c5c1204e317fc73": "completions",
}


def corpus(source):
    manifest = OUTPUT / "snapshots" / (source + ".json")
    if sha(manifest) != source:
        raise ValueError("snapshot")
    docs = json.loads(manifest.read_bytes())["documents"]
    entries = []
    for doc, scope in ORIGINALS.items():
        item = docs[doc]
        path = (OUTPUT / "documents" / item["source"]).resolve()
        if (
            not path.is_relative_to((OUTPUT / "documents").resolve())
            or sha(path) != item["sha256"]
        ):
            raise ValueError("document hash")
        entries.append(
            dict(
                doc=doc,
                scope=scope,
                domain="drilling" if scope == "operations" else "completions",
                title=None,
                content_hash=item["sha256"],
                address=item["address"],
                revision=doc + "-v1",
            )
        )
    for doc, (domain, title, text) in NOTES.items():
        h = sha256(text.encode()).hexdigest()
        entries.append(
            dict(
                doc=doc,
                scope="knowledge",
                domain=domain,
                title=title,
                content_hash=h,
                address=h + "/" + doc + ".txt",
                revision=doc + "-v1",
            )
        )
    return entries


def signed_materials(t, source):
    """Resolve exactly the reviewed revisions. Keep additional private notes out of Git."""
    from ai.knowledge.authorization import from_environment

    review, _ = from_environment(
        t,
        source=source,
        as_of=os.environ["AS_OF"],
        commit=os.environ["REVIEWED_SHA"],
        corpus=os.environ["CORPUS"],
    )
    snapshot = OUTPUT / "snapshots" / (source + ".json")
    if sha(snapshot) != source:
        raise ValueError("source snapshot drift")
    known = json.loads(snapshot.read_bytes())["documents"]
    material = {}
    for item in review["documents"]:
        doc, h = item["doc"], item["content_hash"]
        if item["scope"] == "knowledge":
            note = NOTES.get(doc)
            if note and sha256(note[2].encode()).hexdigest() == h:
                data = note[2].encode()
            else:
                private = OUTPUT / "reviews" / (h + ".txt")
                if private.is_symlink():
                    raise ValueError("untrusted note path")
                data = private.read_bytes()
            if not data.decode("utf8").strip():
                raise ValueError("empty knowledge")
        else:
            record = known[doc]
            root = (OUTPUT / "documents").resolve()
            path = (root / record["source"]).resolve(strict=True)
            if (
                not path.is_relative_to(root)
                or record["address"] != item["address"]
                or record["sha256"] != h
            ):
                raise ValueError("original outside snapshot")
            data = path.read_bytes()
        if sha256(data).hexdigest() != h:
            raise ValueError("unapproved document revision")
        material[doc] = data
    return review, material


def register(r, t, source, *, review=None, approved=None):
    """The existing DEV lab may seed its notes. PROD imports only an independent release review."""
    from datetime import date

    if int(t.release[1:]) > 8:
        signed, material = signed_materials(t, source)
        if (review is not None and review != signed) or (
            approved is not None and approved != digest(signed)
        ):
            raise PermissionError("unexpected review")
        review, approved, entries = signed, digest(signed), signed["documents"]
    else:
        entries = corpus(source)
        material = {k: v[2].encode() for k, v in NOTES.items()}
    from ai.knowledge.succession import REPLACEMENTS, carry

    if t.release in REPLACEMENTS:
        original = json.loads((OUT / "owner-R0002-b.json").read_bytes())
        if (
            not review
            or review != carry(t, original, entries, review["authorization"]["as_of"])
            or approved != digest(review)
        ):
            raise PermissionError("replacement review required")
    if t.env == "PROD":
        if r.role != "OILGAS_RELEASE_OWNER" or not review or digest(review) != approved:
            raise PermissionError("protected review required")
    elif r.role != "OILGAS_DEV_AUTHOR":
        raise PermissionError("DEV review")
    if review is not None:
        if (
            review["environment"] != t.env
            or review["release"] != t.release
            or review["source"] != source
            or review["corpus"] != digest(entries)
            or set(review["decisions"]) != {x["doc"] for x in entries}
        ):
            raise ValueError("misbound review")
        for item in review["decisions"].values():
            if item["status"] != "APPROVED" or not all(
                item[k].strip()
                for k in ("reviewer", "title", "publisher", "license", "reason")
            ):
                raise ValueError("unreviewed publication")
            date.fromisoformat(item["effective"])
    prefix = t.db + ".KNOWLEDGE."
    r.sql("begin")
    try:
        if r.sql(
            "select count(*) from " + prefix + "APPROVED_REVISIONS where release_id=%s",
            params=(t.release,),
        ).fetchone()[0]:
            raise ValueError("immutable review already exists")
        for x in entries:
            doc = x["doc"]
            args = (
                doc,
                x["revision"],
                x["content_hash"],
                x["address"],
                x["scope"],
                x["domain"],
            )
            insert = (
                "insert into " + prefix + "APPROVED_REVISIONS select %s,%s,%s,%s,%s,%s,"
            )
            if review:
                item = review["decisions"][doc]
                result = r.sql(
                    insert + "%s,%s,%s,%s,'APPROVED',to_date(%s),%s",
                    params=(
                        *args,
                        item["title"],
                        item["publisher"],
                        item["license"],
                        t.release,
                        item["effective"],
                        item["reviewer"],
                    ),
                )
            elif doc in NOTES:
                result = r.sql(
                    insert
                    + "%s,'Personal lab','Self-authored',%s,'APPROVED',date '2026-12-14',current_role()",
                    params=(*args, x["title"], t.release),
                )
            else:
                result = r.sql(
                    insert
                    + f"""d.title,a.publisher,a.license_note,%s,'APPROVED',date '2026-12-14',current_role()
                  from {t.db}.MART.DIM_DOCUMENT d join {t.db}.MART.DIM_DATASET a using(source_dataset)
                  where d.doc_id=%s and d.sha256=%s and d.preferred_for_retrieval""",
                    params=(*args, t.release, doc, x["content_hash"]),
                )
            if result.rowcount != 1:
                raise ValueError("revision identity")
            if x["scope"] == "knowledge":
                text = material[doc].decode("utf8")
                values = (
                    x["revision"],
                    x["content_hash"],
                    digest([doc, text]),
                    1,
                    "paragraph 1",
                    0,
                    text,
                )
                existing = r.sql(
                    "select revision_id,content_hash,chunk_id,page_number,location,chunk_index,chunk_text from "
                    + prefix
                    + "REFERENCE_CHUNKS where revision_id=%s and content_hash=%s",
                    params=values[:2],
                ).fetchall()
                if existing and existing != [values]:
                    raise ValueError("reference chunk drift")
                if not existing:
                    r.sql(
                        "insert into "
                        + prefix
                        + "REFERENCE_CHUNKS select %s,%s,%s,%s,%s,%s,%s",
                        params=values,
                    )
        r.sql("commit")
    except Exception:
        r.sql("rollback")
        raise
    with (OUT / (t.env + t.release + "-corpus.json")).open("xb") as f:
        f.write(canonical(entries))
    print("corpus", len(entries), digest(entries))
    return entries


def upload(r, t, source, *, approved=None):
    writer = "OILGAS_DEV_CI" if t.env == "DEV" else "OILGAS_PROD_DEPLOY"
    if r.role != writer:
        raise PermissionError("candidate originals")
    material = None
    if int(t.release[1:]) > 8:
        review, material = signed_materials(t, source)
        entries = review["documents"]
        if approved is None:
            approved = review["corpus"]
    else:
        entries = corpus(source)
    if t.env == "PROD" or approved is not None:
        if digest(entries) != approved:
            raise ValueError("corpus not approved for release")
        rows = r.sql(
            f"""select doc_id,revision_id,content_hash,stage_path,scope_name,domain
            from {t.db}.KNOWLEDGE.APPROVED_REVISIONS where release_id=%s and status='APPROVED'
            and nullif(trim(reviewer),'') is not null""",
            params=(t.release,),
        ).fetchall()
        if sorted(rows) != sorted(
            (
                e["doc"],
                e["revision"],
                e["content_hash"],
                e["address"],
                e["scope"],
                e["domain"],
            )
            for e in entries
        ):
            raise ValueError("current release membership")
    docs = json.loads((OUTPUT / "snapshots" / (source + ".json")).read_bytes())[
        "documents"
    ]
    stage = "@" + t.ai + ".ORIGINALS"
    r.sql(f"create stage if not exists {stage[1:]} encryption=(type='SNOWFLAKE_SSE')")
    for x in entries:
        doc = x["doc"]
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / Path(x["address"]).name
            local.write_bytes(
                material[doc]
                if material is not None
                else NOTES[doc][2].encode()
                if doc in NOTES
                else (OUTPUT / "documents" / docs[doc]["source"]).read_bytes()
            )
            if sha(local) != x["content_hash"]:
                raise ValueError("input changed")
            r.sql(
                f"put '{local.resolve().as_uri()}' {stage}/{x['content_hash']}/ auto_compress=false overwrite=false"
            ).fetchall()
            download = Path(tmp) / "received"
            download.mkdir()
            r.sql(
                f"get {stage}/{x['address']} '{download.resolve().as_uri()}/'"
            ).fetchall()
            if sha(download / local.name) != x["content_hash"]:
                raise ValueError("staged object")
    if len(r.rows(f"list {stage}/")) != len(entries):
        raise ValueError("unexpected staged object")
    print("verified originals", len(entries))


def main():
    """Register signed metadata as reviewer or upload approved originals as builder."""
    import argparse
    from ai.ci.semantic import Target
    from ai.knowledge.authorization import future
    from ai.release.package import package
    from ai.release.verify import reader_session
    from ops.allowance import lease
    from ops.session import session
    from ops.runtime import principal

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["register", "upload"])
    cli.add_argument("--attempt", type=int, default=1)
    cli.add_argument("--restored", action="store_true")
    args = cli.parse_args()
    e = os.environ
    target = Target(e["DEPLOY_ENV"], e["RELEASE_ID"])
    future(target)
    source = e["SNAPSHOT"]
    _, manifest = package(
        target,
        source,
        e["AS_OF"],
        commit=e["REVIEWED_SHA"],
        corpus=e["CORPUS"],
        thin=False,
    )
    op = f"corpus-{target.env}-{target.release}-{args.action}"
    if args.action == "register":
        actor = "owner" if target.env == "PROD" else "dev_author"
        with reader_session(actor, op, manifest, args.attempt) as (run, hold):
            hold.check()
            register(run, target, source)
    else:
        role = "PROD_DEPLOY" if target.env == "PROD" else "DEV_CI"
        with (
            lease(
                op, "candidate", binding=manifest["commit"], attempt=args.attempt
            ) as hold,
            session(restored_snapshot=source if args.restored else None) as admin,
            principal(admin, role) as (builder, _),
        ):
            builder.deadline = hold.deadline
            hold.check()
            upload(builder, target, source, approved=manifest["corpus"])


if __name__ == "__main__":
    main()
