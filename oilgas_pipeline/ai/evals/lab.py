"""Full-data local evidence checks. Never calls a model or a remote service."""

from time import perf_counter
from datetime import date

import duckdb
import pypdfium2 as pdf

from ai.ci.semantic import Target
from ai.knowledge.catalog import Resolver
from ai.knowledge.lab import DB
from ai.release.snapshot import OUTPUT, sha, digest
from ai.evals.evaluate import CONDITIONS, summary


def verify_lab(db=DB):
    with duckdb.connect(str(db), read_only=True) as c:
        sources = {}
        for kind in ("operations", "completions", "knowledge"):
            relation = f"knowledge_r0001.{kind}_doc_source"
            rows = c.sql(f"""select doc_id,revision_id,content_hash,chunk_id,location,chunk_text,scope_name
                          from {relation} order by chunk_id""").fetchall()
            if (
                not rows
                or len(set(r[3] for r in rows)) != len(rows)
                or any(r[-1] != kind for r in rows)
            ):
                raise ValueError("membership")
            sources[kind] = dict(rows=len(rows), digest=digest(rows))
        report = c.execute("""select d.stage_path,e.content_hash,e.page_number,e.ddr_report_id,e.report_date,e.well_key,e.chunk_id
                         from knowledge_r0001.operations_doc_source e join mart_r0001.dim_document d using(doc_id)
                         join mart_r0001.fct_drilling_report r on e.ddr_report_id=r.report_id and e.doc_id=r.pdf_doc_id
                         where e.chunk_text ilike '%stuck pipe%' and r.well_key=e.well_key and r.report_date=e.report_date""").fetchone()
        path, h, page, rid, day, well, chunk = report
        original = OUTPUT / "documents" / path
        with pdf.PdfDocument(original) as doc:
            if (
                sha(original) != h
                or "stuck pipe"
                not in doc[page - 1].get_textpage().get_text_bounded().casefold()
            ):
                raise ValueError("unsupported source")
        lookup = """select chunk_id from knowledge_r0001.operations_doc_source
                  where ddr_report_id=? and report_date=? and well_key=? and chunk_text ilike ? limit 5"""
        if c.execute(lookup, [rid, day, well, "%stuck pipe%"]).fetchall() != [(chunk,)]:
            raise ValueError("citation")
        for args in [
            ("wrong", day, well),
            (rid, date(1970, 1, 1), well),
            (rid, day, "wrong"),
        ]:
            if c.execute(lookup, [*args, "%stuck pipe%"]).fetchall():
                raise ValueError("wrong incident")
        print(
            "Local corpus",
            digest(sources),
            {k: v["rows"] for k, v in sources.items()},
            "PDF page",
            page,
            "confirmed",
        )
        # This is a retrieval policy comparison, not a model performance benchmark.
        resolver = Resolver(Target("DEV", "R0001"), lab=True)
        for experiment, (skills, context, retrieval) in CONDITIONS.items():
            for intent in ("numeric", "term", "event"):
                times = []
                for _ in range(21):
                    start = perf_counter()
                    calls = 0
                    if context and intent == "term":
                        packet = resolver.packet(
                            ["reported NPT"],
                            "drilling",
                            {"structured"},
                            date(2026, 12, 14),
                        )
                        if (
                            packet["bindings"][0]["field"]
                            != "reported_interruption_hours"
                        ):
                            raise ValueError("binding")
                        calls += 1
                    if intent == "numeric":
                        c.execute(
                            "select sum(oil_sm3) from mart_r0001.fct_production_monthly where prod_year=2015"
                        ).fetchone()
                        calls += 1
                    if retrieval == "always" or (
                        retrieval == "conditional" and intent == "event"
                    ):
                        if intent == "event":
                            c.execute(
                                lookup, [rid, day, well, "%stuck pipe%"]
                            ).fetchall()
                        else:
                            c.execute(
                                "select chunk_id from knowledge_r0001.knowledge_doc_source where chunk_text ilike ? limit 5",
                                ["%interruptions%" if intent == "term" else "%oil%"],
                            ).fetchall()
                        calls += 1
                    times.append(
                        {
                            "seconds": perf_counter() - start,
                            "calls": calls,
                            "score": "NOT_EVALUATED",
                        }
                    )
                if intent == "numeric":
                    timing = summary(times[1:])
                    print(
                        experiment,
                        "numeric DuckDB ms",
                        round(times[0]["seconds"] * 1000, 3),
                        round(timing["p50"] * 1000, 3),
                        round(timing["p95"] * 1000, 3),
                        "calls/run",
                        calls,
                    )
        return digest(sources)


if __name__ == "__main__":
    verify_lab()
