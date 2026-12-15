"""Bounded DEV lab corpus. Existing originals stay out of the source distribution."""

from hashlib import sha256
from pathlib import Path
import json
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


def register(r, t, source):
    if r.role != "OILGAS_DEV_AUTHOR" or t.env != "DEV":
        raise PermissionError("DEV review only")
    rows = corpus(source)
    prefix = t.db + ".KNOWLEDGE."
    r.sql("begin")
    try:
        for x in rows:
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
            if doc in NOTES:
                text = NOTES[doc][2]
                result = r.sql(
                    insert
                    + "%s,'Personal lab','Self-authored',%s,'APPROVED',date '2026-12-14',current_role()",
                    params=(*args, x["title"], t.release),
                )
                if result.rowcount != 1:
                    raise ValueError("revision")
                r.sql(
                    "insert into "
                    + prefix
                    + "REFERENCE_CHUNKS select %s,%s,%s,1,'paragraph 1',0,%s",
                    params=(
                        x["revision"],
                        x["content_hash"],
                        digest([doc, text]),
                        text,
                    ),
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
                    raise ValueError("original identity")
        r.sql("commit")
    except Exception:
        r.sql("rollback")
        raise
    (OUT / (t.env + t.release + "-corpus.json")).write_bytes(canonical(rows))
    print("corpus", len(rows), digest(rows))


def upload(r, t, source):
    if t.env != "DEV" or r.role != "OILGAS_DEV_CI":
        raise PermissionError("DEV originals")
    docs = json.loads((OUTPUT / "snapshots" / (source + ".json")).read_bytes())[
        "documents"
    ]
    stage = "@" + t.ai + ".ORIGINALS"
    r.sql(f"create stage if not exists {stage[1:]} encryption=(type='SNOWFLAKE_SSE')")
    for x in corpus(source):
        doc = x["doc"]
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / Path(x["address"]).name
            local.write_bytes(
                NOTES[doc][2].encode()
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
    print("verified originals", len(r.rows(f"list {stage}/")))
