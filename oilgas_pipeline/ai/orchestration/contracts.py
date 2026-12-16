"""Trusted investigation contracts. Scope is explicit and resolved from the current release only."""

import re
from ai.orchestration.investigation import Measurement
from ai.release.snapshot import digest


def production(target, year):
    if type(year) is not int or not 1000 <= year <= 9999:
        raise ValueError("calendar year")
    return Measurement(
        "total_oil_sm3",
        "SV01",
        "TOTAL_OIL_SM3",
        "Sm3",
        f"entire field calendar {year}",
        f"select sum(oil_sm3) from {target.schema('MART')}.FCT_PRODUCTION_MONTHLY where prod_year=%s",
        (year,),
        (f"{year}-01-01", f"{year}-12-31"),
    )


def mapped_water(run, target, lateral):
    """No freeform identifiers, model-selected filings or ratio from an unrelated period."""
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9 _-]{0,63}", lateral):
        raise ValueError("lateral")
    mart = target.schema("MART")
    sql = f"""select well_key,disclosure_id,job_start_date,job_end_date,first_day,last_day,
        mapped_stages,total_base_water_volume_gal,match_status,hfts_well_id
        from {mart}.AGG_FRAC_JOB_STAGE where upper(hfts_well_id)=%s
        and match_status='MATCHED' limit 2"""

    def lookup():
        from ops.session import records

        results = records(run.sql(sql, params=(lateral,)))
        if len(results) != 1 or not run.cur.sfqid:
            raise ValueError("no unique eligible mapping")
        return results[0]

    row = lookup()
    receipt = dict(query=run.cur.sfqid, identity=digest(row))
    well, filing = row["well_key"], row["disclosure_id"]
    if not re.fullmatch(r"API:[0-9]{10}", well) or not re.fullmatch(
        r"[A-Za-z0-9-]{1,80}", filing
    ):
        raise ValueError("unverified entity")
    job = Measurement(
        "water_gal",
        "SV06",
        "WATER_GAL",
        "US gal",
        "disclosure",
        f"""select total_base_water_volume_gal from {mart}.FCT_FRAC_JOB
        where disclosure_id=%s and well_key=%s and date_quality='ok' and job_start_date=%s and job_end_date=%s""",
        (filing, well, row["job_start_date"], row["job_end_date"]),
        tuple(str(row[k]) for k in ("job_start_date", "job_end_date")),
        well,
        filing,
        (("WELL_KEY", well), ("DISCLOSURE_ID", filing)),
    )
    stages = Measurement(
        "mapped_stage_count",
        "SV09",
        "MAPPED_STAGE_COUNT",
        "stages",
        "monitored well",
        f"""select count(distinct stage) from {mart}.FCT_FRAC_STAGE
        where monitored_well=%s and well_key=%s
        having min(stage_date)=%s and max(stage_date)=%s and count(*)=count(distinct stage)""",
        (row["hfts_well_id"], well, row["first_day"], row["last_day"]),
        tuple(str(row[k]) for k in ("first_day", "last_day")),
        well,
        "",
        (("WELL_KEY", well), ("MONITORED_WELL", row["hfts_well_id"])),
    )

    def confirm(key, disclosure):
        if (key, disclosure) != (well, filing) or lookup() != row:
            raise ValueError("mapping drift")
        receipt["confirmation"] = run.cur.sfqid
        return row

    return {"FRACFOCUS_AGENT": job, "HFTS2_AGENT": stages}, confirm, receipt


def incident(run, target, checksum, as_of, well_name, day, phrase, *, candidate=None):
    from ai.orchestration.passages import Passage
    from ai.ci.full import reviewed, serving_members
    from datetime import date

    day = date.fromisoformat(day).isoformat()
    if not 1 <= len(well_name) <= 100 or not 3 <= len(phrase.strip()) <= 160:
        raise ValueError("report filters")
    mart = target.schema("MART")
    rows = run.sql(
        f"""select distinct f.report_id,f.well_key,f.pdf_doc_id
        from {mart}.FCT_DRILLING_ACTIVITY f join {mart}.DIM_WELL w on f.well_key=w.well_key
        where upper(w.well_name)=upper(%s) and f.report_date=%s and f.activity_class='interruption' limit 2""",
        params=(well_name, day),
    ).fetchall()
    if len(rows) != 1 or not all(rows[0]):
        raise ValueError("missing or ambiguous report")
    report, well, doc = rows[0]
    proof = dict(scope=run.cur.sfqid, identity=digest(rows))
    registry = (
        serving_members(run.cur, target, checksum, as_of, manifest=candidate)
        if candidate
        else reviewed(run.cur, target, checksum, as_of)
    )
    if not any(e["doc"] == doc and e["scope"] == "operations" for e in registry):
        raise PermissionError("no accessible evidence")
    c = Measurement(
        "reported_interruption_hours",
        "SV03",
        "REPORTED_INTERRUPTION_HOURS",
        "hours",
        "report",
        f"""select sum(duration_hours) from {mart}.FCT_DRILLING_ACTIVITY
        where report_id=%s and well_key=%s and pdf_doc_id=%s and report_date=%s and activity_class='interruption'""",
        (report, well, doc, day),
        (day, day),
        well,
        "",
        (("WELL_KEY", well), ("REPORT_ID", report), ("PDF_DOC_ID", doc)),
    )
    return {
        "VOLVE_AGENT": c,
        "DOCUMENTS_AGENT": Passage(
            well, (day, day), report, doc, phrase, tuple(registry), as_of
        ),
    }, proof
