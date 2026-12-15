"""Build R0002/R0003 in the local evidence database, retaining R0001 and identical source facts."""

import json
import os
from pathlib import Path
import subprocess
import sys

import duckdb
from ai.knowledge.catalog import register, parse
from ai.knowledge.lab import DB, ROOT
from ai.release.snapshot import fingerprints, digest, sha
from ai.release.inventory import inventory

RELEASES = ("R0001", "R0002", "R0003")


def observe(rid):
    if rid not in RELEASES:
        raise ValueError("unknown release")
    with duckdb.connect(str(DB), read_only=True) as con:
        k = f"knowledge_{rid}"
        m = f"mart_{rid}"
        docs = con.sql(
            f"select revision_id from {k}.approved_document_revisions order by 1"
        ).fetchall()
        corp = {
            name: digest(fingerprints(con, k + "." + name))
            for name in (
                "glossary",
                "operations_doc_source",
                "completions_doc_source",
                "knowledge_doc_source",
                "approved_document_revisions",
            )
        }
        facts = {
            name: digest(fingerprints(con, m + "." + name))
            for name in (
                "fct_production_monthly",
                "agg_frac_job_stage",
                "fct_frac_job",
                "fct_frac_stage",
            )
        }
        ratio = con.execute(
            f"select estimated_gal_per_mapped_stage from {m}.agg_frac_job_stage where hfts_well_id='B2H'"
        ).fetchone()[0]
        original = con.execute(
            f"select chunk_id from {k}.operations_doc_source where chunk_text ilike '%stuck pipe%'"
        ).fetchone()[0]
        rev = con.execute(
            f"select revision_id from {k}.knowledge_doc_source where doc_id='depth'"
        ).fetchone()[0]
    return dict(
        release=rid,
        source=digest(facts),
        corpus=digest(corp),
        ratio=ratio,
        report=original,
        reference=rev,
        documents=[d[0] for d in docs],
    )


def prepare(rid):
    if rid not in RELEASES[1:]:
        raise ValueError("target")
    with duckdb.connect(str(DB)) as c:
        if c.execute(
            "select count(*) from knowledge.approved_revisions where release_id=?",
            [rid],
        ).fetchone()[0]:
            raise ValueError("revision already registered")
        c.execute("begin")
        c.execute(
            """insert into knowledge.approved_revisions select * replace (? as release_id)
            from knowledge.approved_revisions where release_id='R0001' and (doc_id<>'depth' or ?='R0002')""",
            [rid, rid],
        )
        if rid == "R0003":
            p = ROOT / "tests/fixtures/synthetic_documents/revisions/depth.txt"
            prev = c.execute(
                "select revision_id from knowledge.approved_revisions where doc_id='depth' and release_id='R0001'"
            ).fetchone()[0]
            r = register(
                p,
                doc="depth",
                title="Depth revision 2",
                publisher="local",
                license="synthetic test",
                uri=p.name,
                authority="reference",
                domain="depth",
                scope="knowledge",
                effective="2026-12-14",
                supersedes=prev,
            )
            r, chunks = parse(r, p)
            c.execute(
                """insert into knowledge.approved_revisions values
                       ('depth',?,?,?,'knowledge','depth',?,'local','synthetic test',?,'APPROVED','2026-12-14','synthetic lab only')""",
                [r.id, r.sha256, r.sha256 + "/depth.txt", r.title, rid],
            )
            for i, x in enumerate(chunks):
                c.execute(
                    "insert into knowledge.reference_chunks values(?,?,?,null,?,?,?)",
                    [r.id, r.sha256, x.id, x.location, i, x.text],
                )
        c.execute("commit")


def build(rid):
    tool = Path(sys.executable).with_name("dbt.exe" if os.name == "nt" else "dbt")
    variables = {"release_id": rid, "enable_corpus": True, "as_of": "2026-12-14"}
    env = dict(
        os.environ,
        OILGAS_LOCAL_DB=DB.as_posix(),
        DBT_SEND_ANONYMOUS_USAGE_STATS="false",
        DBT_TARGET_PATH="target/replay_" + rid,
        DBT_LOG_PATH="logs/replay_" + rid,
    )
    subprocess.run(
        [
            str(tool),
            "build",
            "--target",
            "local",
            "--vars",
            json.dumps(variables),
            "--no-use-colors",
            "--quiet",
        ],
        env=env,
        cwd=ROOT / "dbt",
        check=True,
    )
    path = ROOT / "dbt" / env["DBT_TARGET_PATH"] / "run_results.json"
    runs = json.loads(path.read_bytes())["results"]
    if any(x["status"] not in {"pass", "success"} for x in runs):
        raise ValueError("incomplete build")
    print(rid, len(runs), "nodes", sha(path), flush=True)


def verify():
    for r in RELEASES:
        folder = "v3_evidence" if r == "R0001" else "replay_" + r
        inv = inventory(ROOT / "dbt" / "target" / folder, "local", r)
        print(r, len(inv["nodes"]), "dependency records", inv["results"])
    first, second, third = [observe(r) for r in RELEASES]
    if not (
        first["corpus"] == second["corpus"] != third["corpus"]
        and first["reference"] != third["reference"]
    ):
        raise ValueError("knowledge revision")
    for key in ["report", "source", "ratio"]:
        if not first[key] == second[key] == third[key]:
            raise ValueError(key)
    print("Retained release fingerprints", first, second["corpus"], third["corpus"])


if __name__ == "__main__":
    if "--build" in sys.argv:
        retained = {"R0001": observe("R0001")}
        for rid in RELEASES[1:]:
            prepare(rid)
            build(rid)
            if any(observe(k) != v for k, v in retained.items()):
                raise ValueError("retained release changed")
            retained[rid] = observe(rid)
    verify()
