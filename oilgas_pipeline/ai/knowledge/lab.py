"""Prepare a separate, local-only DuckDB for the document integration tests."""

from pathlib import Path
import duckdb
from ai.ci.semantic import ROOT
from ai.knowledge.catalog import register, parse, decide
from ai.release.snapshot import sha, OUTPUT, digest

DB = OUTPUT / "state/v3_evidence.duckdb"


def prepare():
    fixtures = ROOT / "tests/fixtures/synthetic_documents"
    with duckdb.connect(str(DB)) as c:
        c.execute("create schema knowledge")
        c.execute("""create table knowledge.approved_revisions(doc_id varchar, revision_id varchar,
            content_hash varchar,stage_path varchar,scope_name varchar,domain varchar,title varchar,
            publisher varchar,license_note varchar,release_id varchar,status varchar,effective_date date,reviewer varchar)""")
        c.execute("""create table knowledge.reference_chunks(revision_id varchar,content_hash varchar,chunk_id varchar,
            page_number int,location varchar,chunk_index int,chunk_text varchar)""")

        def save(doc, rid, h, path, scope, domain, title, publisher, license_note):
            c.execute(
                "insert into knowledge.approved_revisions values(?,?,?,?,?,?,?,?,?,'R0001','APPROVED','2026-12-14','synthetic lab only')",
                [
                    doc,
                    rid,
                    h,
                    h + "/" + path,
                    scope,
                    domain,
                    title,
                    publisher,
                    license_note,
                ],
            )

        for path in sorted(fixtures.glob("*.txt")):
            r = register(
                path,
                doc=path.stem,
                title=path.stem,
                publisher="local",
                license="synthetic test",
                uri=path.name,
                authority="reference",
                domain=path.stem,
                scope="knowledge",
                effective="2026-12-14",
            )
            r, chunks = parse(r, path)
            r = decide(
                decide(r, "REVIEWED", "fixture", "local exercise"),
                "APPROVED",
                "fixture",
                "local exercise",
            )
            save(
                r.doc,
                r.id,
                r.sha256,
                path.name,
                r.scope,
                r.domain,
                r.title,
                r.publisher,
                r.license,
            )
            for i, chunk in enumerate(chunks):
                c.execute(
                    "insert into knowledge.reference_chunks values(?,?,?,null,?,?,?)",
                    [r.id, r.sha256, chunk.id, chunk.location, i, chunk.text],
                )
        # Test identity against two existing extracted documents. No external publication approval.
        with duckdb.connect(
            str(OUTPUT / "state/oilgas_local.duckdb"), read_only=True
        ) as source:
            for scope, where in [
                (
                    "operations",
                    "ddr_report_id is not null and page_number is not null and chunk_text ilike '%stuck pipe%'",
                ),
                ("completions", "c.source_dataset='hfts2' and page_number is not null"),
            ]:
                sql = f"""select c.doc_id,d.sha256,c.stage_path,c.source_dataset,c.title,c.publisher,c.license_note
                    from mart.document_chunk c join mart.dim_document d using(doc_id) where c.{where.removeprefix("c.")}
                    order by c.doc_id limit 1"""
                doc, h, path, domain, title, pub, lic = source.execute(sql).fetchone()
                if sha(OUTPUT / "documents" / path) != h:
                    raise ValueError("stale original")
                save(
                    doc,
                    digest([doc, h]),
                    h,
                    Path(path).name,
                    scope,
                    domain,
                    title,
                    pub,
                    lic,
                )


if __name__ == "__main__":
    if DB.exists():
        raise SystemExit("Use a fresh lab database. No overwrite.")
    prepare()
