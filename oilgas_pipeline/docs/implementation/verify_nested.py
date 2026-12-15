"""Replay Snowflake child receipts against independent facts. No promotion authority."""

import json
from pathlib import Path
import sys
from collections import Counter

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ai.ci.semantic import Target  # noqa: E402
from ai.ci.render import read  # noqa: E402
from ai.evals.runtime import catalog  # noqa: E402
from ai.evals.evaluate import equivalent  # noqa: E402
from ai.release.snapshot import digest  # noqa: E402
from ops.traces import citation_proof, route_proof  # noqa: E402

RUN = ROOT / "reports/runtime"


def load(name):
    return json.loads((RUN / (name + ".json")).read_bytes())


def replay():
    assert __debug__
    refs = read("evals/ground_truth.yaml")
    th = load("threadreads15a")
    cases = catalog()[0]
    corpus = load("DEVR0002-corpus")
    assert digest(corpus) == load("owner-R0002-b")["corpus"]
    sql_count = 0
    citations = 0
    route = 0
    with duckdb.connect(
        str(ROOT.parent / "oilgas_output/state/v3_final.duckdb"), read_only=True
    ) as db:

        def rows(sql):
            return db.execute(sql).fetchall()

        proxy = rows(refs["proxy"][4])
        failures = rows(refs["failures"][4])
        totals = rows(refs["weather"][4])
        daily = rows("""select report_id,pdf_doc_id,seq,activity_type,
                         datediff('second',dtim_start_utc,dtim_end_utc)/3600.0
                       from mart.fct_drilling_activity where report_id='15_9_19_BT2_1998_01_11'""")
        observed = rows("""select equip_class,report_id,pdf_doc_id,cast(report_date as varchar),count(distinct seq)
                         from mart.fct_equipment_failure group by 1,2,3,4""")
        for key, thread in th.items():
            run, case = key.split("-")
            rev = {"preseal15z": "e", "preseal15w": "d", "preseal15p": "c"}[run]
            obs = load("release-r0002-" + rev + "/" + run + "-observations")
            if rev == "c":
                obs["events"].update(load("late15a"))
            response = load(key)
            assert response["question"] == cases[case]["question"]
            proof = route_proof(
                Target("PROD", "R0002"),
                response,
                obs["events"],
                obs["versions"],
                thread=thread,
            )
            route += int(
                proof["child"] in {s + "_AGENT" for s in cases[case]["routes"]}
            )
            if key in (
                "preseal15p-OG014",
                "preseal15p-OG015",
                "preseal15w-OG016",
                "preseal15z-OG043",
            ):
                verified = citation_proof(response, thread, corpus)
                assert {v["doc"] for v in verified} == {
                    dict(
                        OG014="30196d093057b3e7",
                        OG015="depth",
                        OG016="30196d093057b3e7",
                        OG043="volume",
                    )[case]
                }
                citations += len(verified)
            (msg,) = [
                x
                for x in thread["sql"]["messages"]
                if x["message_id"] == thread["message"]
            ]
            for block in msg["message_payload"]["content"]:
                tool = block.get("tool_result", {})
                if tool.get("name") != "system_execute_sql":
                    continue
                data = tool["content"][0]["json"]["result_set"]
                names = [x["name"] for x in data["resultSetMetaData"]["rowType"]]
                records = [dict(zip(names, r, strict=True)) for r in data["data"]]
                if case in ("OG011", "OG043"):
                    (col,) = [
                        n
                        for n in names
                        if n
                        in (
                            "JOB_PROXY_GAL",
                            "EST_GAL_PER_MAPPED_STAGE",
                            "GAL_PER_STAGE",
                        )
                    ]
                    expected = (
                        proxy
                        if case == "OG011"
                        else [r for r in proxy if r[0] == "B2H"]
                    )
                    assert equivalent(
                        expected,
                        [
                            (
                                x["HFTS_WELL_ID"],
                                None if x[col] is None else float(x[col]),
                            )
                            for x in records
                        ],
                    )
                    assert all(
                        (x["MATCH_STATUS"] == "MATCHED") == (x[col] is not None)
                        for x in records
                    )
                elif case == "OG005":
                    assert equivalent(
                        totals,
                        [
                            (float(x["HRS"]),)
                            for x in records
                            if x["ACTIVITY_TYPE"] == "waiting on weather"
                        ],
                    )
                elif case == "OG034":
                    if "REPORT_ID" in names:
                        sample = [
                            (
                                x["EQUIP_CLASS"],
                                x["REPORT_ID"],
                                x["PDF_DOC_ID"],
                                x["REPORT_DATE"],
                                int(x["FAILURE_RECORDS"]),
                            )
                            for x in records
                        ]
                        assert len(sample) == 50 and not (
                            Counter(sample) - Counter(observed)
                        )
                        assert (
                            sorted(x[3] for x in sample)
                            == sorted(x[3] for x in observed)[:50]
                        )
                    else:
                        assert equivalent(
                            failures,
                            [
                                (x["EQUIP_CLASS"], int(x["FAILURE_RECORDS"]))
                                for x in records
                            ],
                        )
                elif case == "OG016":
                    assert equivalent(
                        daily,
                        [
                            (
                                x["REPORT_ID"],
                                x["PDF_DOC_ID"],
                                int(x["SEQ"]),
                                x["ACTIVITY_TYPE"],
                                float(x["DURATION_HOURS_VALUE"]),
                            )
                            for x in records
                        ],
                    )
                else:
                    raise AssertionError(key)
                sql_count += 1
        assert len(th) == 15 and sql_count == 8
        print(
            "Historical candidate diagnostics",
            len(th),
            "expected route",
            route,
            "SQL comparisons",
            sql_count,
            "matched annotations",
            citations,
        )

    legacy = load("threadsdev15b")
    for run in (
        "matched15k",
        "held15n",
        *[
            p.name.removesuffix("-evidence.json")
            for p in sorted(RUN.glob("correct15f*-evidence.json"))
        ],
    ):
        batch = load(run + "-evidence")
        counts = Counter()
        for key, timing in batch["timings"].items():
            job = timing["job"]
            if job["topology"] != "router":
                continue
            counts["observed"] += 1
            if "error" in timing:
                counts["failed"] += 1
                continue
            response = load(key)
            assert digest(response) == timing["response"]
            try:
                (thread,) = batch.get("threads", legacy).get(key, [])
                events = dict(batch["events"])
                if run.startswith("correct15f") and job["case"] == "OG043":
                    events.update(load("delayed15f"))
                proof = route_proof(
                    Target("DEV", "R0002"),
                    response,
                    events,
                    batch["versions"],
                    thread=thread,
                )
            except (KeyError, ValueError, PermissionError, TypeError):
                counts["incomplete"] += 1
            else:
                counts["bound"] += 1
                counts["bound and expected route"] += int(
                    proof["child"]
                    in {
                        job["experiment"] + "_" + s + "_AGENT"
                        for s in cases[job["case"]]["routes"]
                    }
                )
        print(run, dict(counts))


if __name__ == "__main__":
    replay()
