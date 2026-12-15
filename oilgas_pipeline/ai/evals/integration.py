"""Read-only R0001 case checks on real facts, a PDF and two synthetic references.

No live agent, model output, principal or approval is simulated as a passing evaluation.
"""

import asyncio
from datetime import date
import duckdb
import pypdfium2 as pdf

from ai.ci.semantic import ROOT, Target
from ai.evals.evaluate import retrieval
from ai.evals.replay import observe
from ai.knowledge.lab import DB
from ai.knowledge.catalog import Resolver
from ai.orchestration.explicit import answer, Evidence, ALLOWED
from ai.release.snapshot import digest, OUTPUT, sha

# Positive labels pinned to this local corpus only. Never score a changed revision.
LABELS = {
    "operations": (
        "443a07f74b7b93b6f89b55045ea3b520543b24e5cd1fba8fd76639edfee49835",
        "stuck pipe",
    ),
    "depth": (
        "39c6537a25380a5721438fd92342e1045d11678a9901bd3cda4f7028e7008256",
        "vertical distance relative to a reference datum",
    ),
    "completions": (
        "a8c919d292453a4daf266d9a354649b4e11c5b7af999edc3ab677bc7e34f6227",
        "possible influences that require independent evidence",
    ),
}


def passage(con, key, where, args):
    label, quote = LABELS[key]
    if key == "operations":
        rows = con.execute(
            """select e.chunk_id,e.chunk_text,e.content_hash,d.stage_path,e.page_number,
                    e.ddr_report_id,e.well_key,e.report_date from knowledge_r0001.operations_doc_source e
                    join mart_r0001.dim_document d using(doc_id) where """
            + where
            + " order by e.chunk_id limit 5",
            args,
        ).fetchall()
    else:
        rows = con.execute(
            """select chunk_id,chunk_text,content_hash from knowledge_r0001.knowledge_doc_source
                     where doc_id=? and chunk_text ilike ? order by chunk_id limit 5""",
            [key, "%" + args[0] + "%"],
        ).fetchall()
    precision, recall = retrieval([label], [x[0] for x in rows])
    if (precision, recall) != (1, 1):
        raise ValueError("unmatched reviewed evidence")
    chunk, text, expected, *metadata = rows[0]
    if metadata:
        path, page, report, well, day = metadata
        original = (OUTPUT / "documents" / path).resolve()
        if not original.is_relative_to((OUTPUT / "documents").resolve()):
            raise ValueError("unexpected path")
        with pdf.PdfDocument(original) as doc:
            source = doc[page - 1].get_textpage().get_text_bounded()
    else:
        original = ROOT / "tests/fixtures/synthetic_documents" / (key + ".txt")
        source = original.read_text(encoding="utf8")
    if (
        sha(original) != expected
        or quote not in text.casefold()
        or quote not in source.casefold()
    ):
        raise ValueError("unsupported passage")
    return chunk, metadata


def fixture_plan(*agents):
    """Explicit offline wiring for local evidence tests. No routing score."""

    def make(request, question, names, remaining, packet, previous):
        tasks = []
        for i, name in enumerate(agents):
            dependent = name == "DOCUMENTS_AGENT" and "VOLVE_AGENT" in agents
            tasks.append(
                dict(
                    id="t" + str(i),
                    agent=name,
                    objective="Collect domain evidence",
                    inputs=["question"] + (["prior_evidence"] if dependent else []),
                    dependencies=["t0"] if dependent else [],
                    condition="on_success" if dependent else "always",
                    retry="once_on_timeout",
                    evidence={
                        "DOCUMENTS_AGENT": "observation",
                        "KNOWLEDGE_AGENT": "reference",
                    }.get(name, "measurement"),
                    output="evidence_v1",
                )
            )
        return dict(
            request=request,
            tasks=tasks,
            decision="execute" if agents else "clarify",
            synthesis="mapped_water_proxy"
            if "FRACFOCUS_AGENT" in agents and "HFTS2_AGENT" in agents
            else (
                "incident"
                if "DOCUMENTS_AGENT" in agents and "VOLVE_AGENT" in agents
                else "report"
            ),
            termination="all_terminal",
        )

    return make


async def run():
    t = Target("DEV", "R0001")
    d = observe(t.release)
    packet = Resolver(t, lab=True).packet(
        ["reported NPT"], "drilling", {"structured"}, date(2026, 12, 14)
    )
    manifest = dict(
        release=t.release,
        namespace=t.ai,
        data=d["source"],
        corpus=d["corpus"],
        versions={n: "VERSION$2" for n in ALLOWED},
        approved_packets={digest(packet)},
    )
    with duckdb.connect(str(DB), read_only=True) as con:
        records = {}

        def record(
            agent,
            metric,
            value,
            unit,
            grain,
            well,
            period,
            sources,
            claim="measurement",
            filing="",
        ):
            q = digest([agent, metric, period, sources])
            e = Evidence(
                t.release,
                d["source"],
                d["corpus"],
                t.ai + "." + agent,
                "VERSION$2",
                q,
                metric,
                value,
                unit,
                grain,
                well,
                period,
                sources,
                "complete",
                claim,
                filing=filing,
            )
            records[q] = e
            return e

        async def call(name, task, sub):
            if name == "VOLVE_AGENT":
                if "reported_interruption_hours" not in task:
                    raise ValueError("metric not bound")
                report, well, day, hours = con.execute(
                    """select report_id,well_key,report_date,sum(duration_hours)
                    from mart_r0001.fct_drilling_activity where activity_class='interruption'
                    and well_key=? and report_date=? group by 1,2,3""",
                    ["VOLVE:15/9-19 BT2", date(1998, 1, 11)],
                ).fetchone()
                return record(
                    name,
                    "reported_interruption_hours",
                    hours,
                    "hours",
                    "report",
                    well,
                    (day.isoformat(),),
                    (report,),
                )
            if name == "DOCUMENTS_AGENT":
                if "Validated inputs " in task:
                    import json

                    x = json.loads(task.split("Validated inputs ")[1])[0]
                    (rid,), well, (day,) = x["sources"], x["entity"], x["period"]
                    where = "e.ddr_report_id=? and e.well_key=? and e.report_date=? and e.chunk_text ilike ?"
                    args = [rid, well, day, "%stuck pipe%"]
                else:
                    where, args = "e.chunk_text ilike ?", ["%stuck pipe%"]
                chunk, (_, page, rid, well, day) = passage(
                    con, "operations", where, args
                )
                return record(
                    name,
                    chunk,
                    None,
                    "",
                    "page " + str(page),
                    well,
                    (day.isoformat(),),
                    (rid,),
                    "observation",
                )
            if name == "KNOWLEDGE_AGENT":
                key, term = (
                    ("depth", "TVD")
                    if "TVD" in task
                    else ("completions", "stage spacing")
                )
                chunk, _ = passage(con, key, None, [term])
                return record(
                    name, key, None, "", "text", "", (), (chunk,), "reference"
                )
            if name == "FRACFOCUS_AGENT":
                ((well, filing, start, end, gallons),) = (
                    con.execute("""select j.well_key,j.disclosure_id,j.job_start_date,
                    j.job_end_date,j.total_base_water_volume_gal from mart_r0001.fct_frac_job j
                    join mart_r0001.dim_well w using(well_key) where w.hfts_well_id='B2H' and j.date_quality='ok'""").fetchall()
                )
                return record(
                    name,
                    "water_gal",
                    gallons,
                    "US gal",
                    "disclosure",
                    well,
                    (str(start), str(end)),
                    (filing,),
                    filing=filing,
                )
            if name == "HFTS2_AGENT":
                well, first, last, n = (
                    con.execute("""select well_key,min(stage_date),max(stage_date),count(distinct stage)
                    from mart_r0001.fct_frac_stage where monitored_well='B2H' group by 1""").fetchone()
                )
                return record(
                    name,
                    "mapped_stage_count",
                    n,
                    "stages",
                    "monitored well",
                    well,
                    (str(first), str(last)),
                    ("B2H",),
                )
            raise PermissionError(name)

        def bridge(well, filing):
            result = con.execute(
                """select match_status,well_key,disclosure_id,mapped_stages,total_base_water_volume_gal
                        from mart_r0001.agg_frac_job_stage where well_key=? and disclosure_id=?""",
                [well, filing],
            )
            keys = [x[0] for x in result.description]
            (row,) = result.fetchall()
            return dict(zip(keys, row))

        for question, context, names in [
            ("Quote the Volve report about stuck pipe.", None, ["DOCUMENTS_AGENT"]),
            ("What is TVD in the training note?", None, ["KNOWLEDGE_AGENT"]),
            (
                "Quote the report for coded NPT on Volve 15/9-19 BT2 on 1998-01-11.",
                packet,
                ["VOLVE_AGENT", "DOCUMENTS_AGENT"],
            ),
            (
                "Estimate B2H water per stage and discuss possible factors.",
                None,
                ["FRACFOCUS_AGENT", "HFTS2_AGENT", "KNOWLEDGE_AGENT"],
            ),
        ]:
            result = await answer(
                question,
                manifest,
                ALLOWED,
                call,
                records.get,
                packet=context,
                bridge=bridge,
                planner=fixture_plan(*names),
            )
            evidence = result["evidence"]
            if (
                result["status"] != "OK"
                or list(evidence) != names
                or result["calls"] != len(names)
            ):
                raise ValueError((names, result["status"]))
            if context and evidence["VOLVE_AGENT"].value != 3:
                raise ValueError("incorrect event metric")
            if len(names) == 3 and result["synthesis"]["estimate"] != 547234.6:
                raise ValueError("incorrect proxy")
            print("PASS local", ", ".join(names), result["calls"], "calls")
        denied = await answer(
            "What is TVD?",
            manifest,
            set(),
            call,
            records.get,
            planner=fixture_plan("KNOWLEDGE_AGENT"),
        )
        if denied["status"] != "DENIED" or denied["calls"] != 0:
            raise ValueError("authorization")
        print("PASS local denied access without retrieval")


if __name__ == "__main__":
    asyncio.run(run())
