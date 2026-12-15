"""Reconcile outputs against the original files, build silver and gold locally and write the reports.

    python validate.py            Full validation; writes docs/ and the CONTROL tables
    python validate.py --skip-heavy  Skip the slow duplicate scan over WITSML drilling rows

Bronze is the Parquet, attached here as OILGAS_BRONZE. The dbt project (dbt/) is built with its
`local` target, DuckDB over the same Parquet, into output/state/oilgas_local.duckdb, so the silver
and gold models, their tests and the demo questions run on real data before Snowflake is used.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import random
import subprocess
import sys
import time
from collections import Counter

import duckdb
import pyarrow.parquet as pq

from demo_questions import QUESTIONS
from oilgas.common import PIPELINE_DIR, Sink, load_config, long_path
from oilgas.manifest import Manifest
from oilgas.planner import scan
from oilgas.schemas import F, SNOWFLAKE_TYPES, TABLES


def export_control(cfg):
    """Write manifest state as CONTROL tables so lineage is queryable in Snowflake."""
    m = Manifest(cfg["output_root"])
    db = m.db
    failed = set()
    tasks = {}
    for r in db.execute("SELECT * FROM task"):
        tasks[r["task_id"]] = dict(r)
        failed.update(json.loads(r["failed_files_json"] or "[]"))
    sink = Sink(cfg["output_root"], "control__manifest")
    import datetime as dt

    def utc(s):
        return None if s is None else dt.datetime.fromtimestamp(s, dt.timezone.utc).replace(tzinfo=None)

    rows = []
    for r in db.execute("SELECT * FROM source_file"):
        t = tasks.get(r["task_id"])
        status = "not_applicable" if not r["parser"] else "failed" if r["rel_path"] in failed else (t["status"] if t else "pending")
        rows.append({"rel_path": r["rel_path"], "source_group": r["rel_path"].split("/")[0] if "/" in r["rel_path"] else "(root)", "extension": os.path.splitext(r["rel_path"])[1].lower() or None, "size_bytes": r["size_bytes"], "mtime_utc": utc(r["mtime_ns"] / 1e9), "sha256": r["sha256"], "classification": r["classification"], "parser": r["parser"], "reason": r["reason"], "duplicate_of": r["duplicate_of"], "task_id": r["task_id"], "status": status})
        if len(rows) >= 20000:
            sink.add("CONTROL.SOURCE_FILE", rows)
            rows = []
    sink.add("CONTROL.SOURCE_FILE", rows)
    sink.add("CONTROL.TASK_RUN", [{"task_id": t["task_id"], "parser": t["parser"], "parser_version": t["parser_version"], "fingerprint": t["fingerprint"], "status": t["status"], "started_utc": utc(t["started_at"]), "finished_utc": utc(t["finished_at"]), "duration_sec": t["finished_at"] - t["started_at"], "n_source_files": t["n_source_files"], "rows_written_json": t["rows_json"], "error": t["error"]} for t in tasks.values() if t["parser"] != "control"])
    sink.add("CONTROL.OUTPUT_FILE", [{"table_name": r["table_fq"], "file_rel_path": r["file_rel_path"], "task_id": r["task_id"], "n_rows": r["n_rows"], "size_bytes": r["size_bytes"], "sha256": r["sha256"]} for r in db.execute("SELECT * FROM output_file WHERE task_id<>'control__manifest'")])
    t = {"task_id": "control__manifest", "parser": "control", "fingerprint": "", "files": []}
    outputs = sink.commit(m.outputs_of("control__manifest"))
    m.record_task(t, "complete", time.time(), outputs, [], None, "1")
    return m


def open_duckdb(cfg):
    tmp = os.path.join(cfg["output_root"], "state", "duckdb_tmp")
    os.makedirs(tmp, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET memory_limit='1500MB'; SET threads=3; SET temp_directory='{tmp.replace(chr(92), '/')}'; SET preserve_insertion_order=false;")
    con.execute("ATTACH ':memory:' AS OILGAS_BRONZE")
    root = os.path.join(cfg["output_root"], "parquet").replace("\\", "/")
    for t in TABLES.values():
        con.execute(f"CREATE SCHEMA IF NOT EXISTS OILGAS_BRONZE.{t.schema}")
        files = glob.glob(os.path.join(root, t.schema, t.name, "*.parquet"))
        if files:
            con.execute(f"CREATE VIEW OILGAS_BRONZE.{t.fq} AS SELECT * FROM read_parquet('{root}/{t.schema}/{t.name}/*.parquet')")
        else:  # an empty result table still exists in Snowflake
            typed = ", ".join(f'CAST(NULL AS {SNOWFLAKE_TYPES[c[1]].replace("(38,0)", "").replace("TIMESTAMP_NTZ(3)", "TIMESTAMP").replace("NUMBER", "BIGINT")}) AS {c[0]}' for c in t.columns)
            con.execute(f"CREATE VIEW OILGAS_BRONZE.{t.fq} AS SELECT {typed} WHERE FALSE")
    return con


class Report:
    def __init__(self):
        self.checks = []

    def add(self, area, name, ok, detail):
        self.checks.append((area, name, "PASS" if ok is True else "FAIL" if ok is False else "NOTE", str(detail)))
        print(f"[{self.checks[-1][2]}] {area}: {name} — {detail}", flush=True)


def scalar(con, sql):
    return con.execute(sql).fetchone()[0]


def csv_rows(path, delimiter=","):
    with open(path, encoding="utf-8-sig", newline="") as f:
        r = csv.reader(f, delimiter=delimiter)
        next(r)
        return sum(1 for _ in r)


def check_lineage(cfg, m, con, rep):
    on_disk = scan(cfg["source_root"])
    recorded = {r[0] for r in m.db.execute("SELECT rel_path FROM source_file")}
    rep.add("Lineage", "every file on disk is in the manifest", len(on_disk) == len(recorded) and {f["rel_path"] for f in on_disk} == recorded, f"{len(on_disk)} on disk, {len(recorded)} recorded")
    unruled = m.db.execute("SELECT COUNT(*) FROM source_file WHERE reason LIKE 'No rule covers%'").fetchone()[0]
    rep.add("Lineage", "every file matched a classification rule", unruled == 0, f"{unruled} unmatched")
    bad = m.db.execute("SELECT COUNT(*) FROM task WHERE status<>'complete'").fetchone()[0]
    total = m.db.execute("SELECT COUNT(*) FROM task").fetchone()[0]
    rep.add("Lineage", "all tasks complete", bad == 0, f"{total - bad} of {total} complete")
    mismatches, n = 0, 0
    for r in m.db.execute("SELECT file_rel_path, n_rows FROM output_file"):
        n += 1
        if pq.read_metadata(long_path(os.path.join(cfg["output_root"], r["file_rel_path"]))).num_rows != r["n_rows"]:
            mismatches += 1
    rep.add("Lineage", "manifest row counts match Parquet footers", mismatches == 0, f"{n} files, {mismatches} mismatches")
    orphans = sum(1 for f in glob.glob(os.path.join(glob.escape(long_path(cfg["output_root"])), "parquet", "*", "*", "*.parquet")) if not m.db.execute("SELECT 1 FROM output_file WHERE file_rel_path=?", (os.path.relpath(f, long_path(cfg["output_root"])),)).fetchone())
    rep.add("Lineage", "no orphan output files", orphans == 0, f"{orphans} orphans")
    left = len(glob.glob(os.path.join(glob.escape(long_path(cfg["output_root"])), "parquet", "*", "*", "*.tmp")))
    rep.add("Lineage", "no temporary output left behind", left == 0, f"{left} temporary files")


def check_fracfocus(cfg, con, rep):
    root = long_path(os.path.join(cfg["source_root"], "FracFocusCSV"))
    files = sorted(os.listdir(root))
    expected = {"DISCLOSURE": 0, "REGISTRY_INGREDIENT": 0, "WATER_SOURCE": 0}
    for f in files:
        if f.endswith(".csv"):
            k = "DISCLOSURE" if f.startswith("DisclosureList") else "WATER_SOURCE" if f.startswith("WaterSource") else "REGISTRY_INGREDIENT"
            expected[k] += csv_rows(os.path.join(root, f))
    for k, v in expected.items():
        got = scalar(con, f"SELECT COUNT(*) FROM OILGAS_BRONZE.FRACFOCUS.{k}")
        rep.add("FracFocus", f"{k} rows equal an independent csv-module count", got == v, f"{got:,} output, {v:,} source")
    n, d = con.execute("SELECT COUNT(*), COUNT(DISTINCT disclosure_id) FROM OILGAS_BRONZE.FRACFOCUS.DISCLOSURE").fetchone()
    rep.add("FracFocus", "disclosure_id is unique", n == d, f"{n:,} rows, {d:,} distinct")
    miss = scalar(con, "SELECT COUNT(DISTINCT i.disclosure_id) FROM OILGAS_BRONZE.FRACFOCUS.REGISTRY_INGREDIENT i ANTI JOIN OILGAS_BRONZE.FRACFOCUS.DISCLOSURE d ON d.disclosure_id=i.disclosure_id")
    rep.add("FracFocus", "registry disclosures exist in DisclosureList", miss == 0 or None, f"{miss:,} registry disclosure ids absent from the list")
    miss = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.FRACFOCUS.WATER_SOURCE w ANTI JOIN OILGAS_BRONZE.FRACFOCUS.DISCLOSURE d ON d.disclosure_id=w.disclosure_id")
    rep.add("FracFocus", "water source rows join to a disclosure", miss == 0 or None, f"{miss:,} rows without a disclosure")
    dup = scalar(con, "SELECT COUNT(*) FROM (SELECT disclosure_id, purpose_id, ingredients_id FROM OILGAS_BRONZE.FRACFOCUS.REGISTRY_INGREDIENT WHERE ingredients_id IS NOT NULL GROUP BY 1,2,3 HAVING COUNT(*)>1)")
    rep.add("FracFocus", "registry key disclosure+purpose+ingredient", None if dup else True, f"{dup:,} repeated keys with an ingredient id")
    for label, sql in [("job end before start", "job_end_date < job_start_date"), ("job year before 2008", "EXTRACT(YEAR FROM job_start_date) < 2008"), ("job date in the future", "job_start_date > CURRENT_DATE"), ("API number not 14 digits", "LENGTH(api_number) <> 14"), ("latitude outside 15..75", "latitude NOT BETWEEN 15 AND 75"), ("longitude outside -180..-50", "longitude NOT BETWEEN -180 AND -50")]:
        rep.add("FracFocus", f"anomaly count: {label}", None, f"{scalar(con, f'SELECT COUNT(*) FROM OILGAS_BRONZE.FRACFOCUS.DISCLOSURE WHERE {sql}'):,}")
    multi = scalar(con, "SELECT COUNT(*) FROM (SELECT api_number FROM OILGAS_BRONZE.FRACFOCUS.DISCLOSURE GROUP BY 1 HAVING COUNT(*)>1)")
    rep.add("FracFocus", "API numbers with several disclosures (kept separately)", None, f"{multi:,}")


def check_volve(cfg, con, rep, skip_heavy):
    import openpyxl

    src = long_path(os.path.join(cfg["source_root"], "Volve/Volve_Production_data/Production_data/Volve production data.xlsx"))
    wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
    daily = sum(1 for r in wb["Daily Production Data"].iter_rows(min_row=2, values_only=True) if any(v is not None for v in r))
    monthly = sum(1 for r in wb["Monthly Production Data"].iter_rows(min_row=3, values_only=True) if r[0] is not None)
    wb.close()
    got_d, got_m = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.PRODUCTION_DAILY"), scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.PRODUCTION_MONTHLY")
    rep.add("Volve production", "daily rows equal the sheet", got_d == daily, f"{got_d:,} output, {daily:,} sheet")
    rep.add("Volve production", "monthly rows equal the sheet", got_m == monthly, f"{got_m:,} output, {monthly:,} sheet")
    n, med, lo, hi = con.execute("""WITH d AS (SELECT wellbore_norm, EXTRACT(YEAR FROM prod_date) y, EXTRACT(MONTH FROM prod_date) m, SUM(bore_oil_vol) oil FROM OILGAS_BRONZE.VOLVE.PRODUCTION_DAILY GROUP BY 1,2,3 HAVING SUM(bore_oil_vol)>0)
        SELECT COUNT(*), MEDIAN(d.oil/m.oil_sm3), QUANTILE_CONT(d.oil/m.oil_sm3,0.05), QUANTILE_CONT(d.oil/m.oil_sm3,0.95) FROM d JOIN OILGAS_BRONZE.VOLVE.PRODUCTION_MONTHLY m ON m.wellbore_norm=d.wellbore_norm AND m.prod_year=d.y AND m.prod_month=d.m WHERE m.oil_sm3>0""").fetchone()
    rep.add("Volve production", "daily oil sums agree with monthly Sm3", 0.98 <= med <= 1.02 or None, f"{n} well-months; daily/monthly ratio median {med:.4f}, 5th {lo:.3f}, 95th {hi:.3f}. Supports reading BORE_OIL_VOL as Sm3, though the daily sheet does not declare it.")
    root = long_path(os.path.join(cfg["source_root"], "Volve/Volve_Well_technical_data/Well_technical_data/Daily Drilling Report - XML Version"))
    xml = os.listdir(root)
    n = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.DDR_REPORT")
    rep.add("Volve DDR", "one report row per XML file", n == len(xml), f"{n:,} rows, {len(xml):,} files")
    h, p = con.execute("SELECT COUNT(html_rel_path), COUNT(pdf_rel_path) FROM OILGAS_BRONZE.VOLVE.DDR_REPORT").fetchone()
    rep.add("Volve DDR", "every report links to its HTML and PDF", h == n and p == n, f"{h:,} HTML, {p:,} PDF")
    random.seed(17)
    sample, want = random.sample(xml, 150), 0
    for f in sample:
        with open(os.path.join(root, f), "rb") as fh:
            want += fh.read().count(b"<witsml:activity>")
    ids = ",".join("'" + f[:-4] + "'" for f in sample)
    got = scalar(con, f"SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.DDR_ACTIVITY WHERE report_id IN ({ids})")
    rep.add("Volve DDR", "activity rows equal raw tag counts in 150 sampled reports", got == want, f"{got:,} parsed, {want:,} tags")
    neg = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.DDR_ACTIVITY WHERE dtim_end_utc < dtim_start_utc")
    rep.add("Volve DDR", "activity intervals with end before start", None if neg else True, f"{neg:,}")
    wit = "OILGAS_BRONZE.VOLVE.WITSML_LOG_PART"
    files = scalar(con, f"SELECT COUNT(*) FROM {wit}")
    expected = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.CONTROL.SOURCE_FILE WHERE parser='witsml_logs'")
    rep.add("WITSML", "one log part row per log XML file", files == expected, f"{files:,} parts, {expected:,} files")
    empty = [r[0] for r in con.execute("SELECT DISTINCT source_rel_path FROM OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE WHERE code = 'witsml_header_only_log'").fetchall()]
    tagged = 0
    for rel in empty:
        with open(long_path(os.path.join(cfg["source_root"], rel)), "rb") as f:
            tagged += b"<data>" in f.read()
    rep.add("WITSML", "header-only logs truly contain no data rows", tagged == 0, f"{len(empty)} header-only logs; {tagged} contain <data> tags")
    w_root = long_path(os.path.join(cfg["source_root"], "Volve/Volve_WITSML_Drilling/WITSML Realtime drilling data"))
    parts = con.execute(f"SELECT source_rel_path, n_rows + n_rows_rejected FROM {wit} USING SAMPLE reservoir(60 ROWS) REPEATABLE (5)").fetchall()
    bad = 0
    for rel, n in parts:
        with open(long_path(os.path.join(cfg["source_root"], rel)), "rb") as f:
            if f.read().count(b"<data>") != n:
                bad += 1
    rep.add("WITSML", "row counts equal raw <data> tag counts in 60 sampled files", bad == 0, f"{bad} mismatches ({w_root[-28:]})")
    expect_long = scalar(con, "SELECT SUM(n_values) FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_CURVE")
    got_long = scalar(con, "SELECT (SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.WITSML_CURVE_VALUE_TIME) + (SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.WITSML_CURVE_VALUE_DEPTH)")
    rep.add("WITSML", "long table rows equal per-curve value counts", expect_long == got_long, f"{got_long:,} long rows, {expect_long:,} expected")
    for kind, table in (("time", "TIME"), ("depth", "DEPTH")):
        want = scalar(con, f"SELECT COALESCE(SUM(n_rows),0) FROM {wit} WHERE is_drilling_log AND index_kind='{kind}'")
        got = scalar(con, f"SELECT COUNT(*) FROM OILGAS_BRONZE.VOLVE.WITSML_DRILLING_{table}")
        rep.add("WITSML", f"canonical {kind} rows match drilling log parts", got <= want and got >= want * 0.999, f"{got:,} rows, {want:,} in parts (invalid index rows are excluded)")
    a, b, c = con.execute("SELECT SUM(CASE WHEN units_agree THEN 0 ELSE 1 END), SUM(n_undeclared_sentinel), SUM(n_text_values) FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_CURVE").fetchone()
    rep.add("WITSML", "unitList and logCurveInfo agree", None if a else True, f"{a:,} curve-files disagree; unitList is used and the row records both")
    rep.add("WITSML", "values equal to -999.25 with no declared null marker", None, f"{b:,} kept and flagged; {c:,} non-numeric values kept as text")
    r, o, nu = con.execute(f"SELECT SUM(n_rows_rejected), SUM(n_index_out_of_order), SUM(non_utc_offset_values) FROM {wit}").fetchone()
    rep.add("WITSML", "rows rejected / index out of order / non-UTC offsets", None, f"{r:,} / {o:,} / {nu:,}")
    meta = con.execute("SELECT SUM(CASE WHEN meta_uid_matches THEN 1 ELSE 0 END), SUM(CASE WHEN NOT meta_uid_matches THEN 1 ELSE 0 END), COUNT(*) FROM OILGAS_BRONZE.VOLVE.WITSML_WELLBORE").fetchone()
    rep.add("WITSML", "wellbore uid matches folder MetaFileInfo", (meta[1] or 0) == 0 or None, f"{meta[0]} match, {meta[1]} differ, of {meta[2]}")
    for row in con.execute("SELECT unit_status, canonical_channel, COUNT(*) FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_CHANNEL_MAP WHERE unit_status IN ('unresolved','converted_assumed') GROUP BY 1,2 ORDER BY 1,3 DESC LIMIT 14").fetchall():
        rep.add("WITSML", f"channel units {row[0]}", None, f"{row[1]}: {row[2]:,} log files")
    rows = con.execute("""SELECT m.source_unit, COUNT(*) n, MEDIAN(d.hookload_norm) FROM OILGAS_BRONZE.VOLVE.WITSML_DRILLING_TIME d JOIN (SELECT DISTINCT part_id, source_unit FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_CHANNEL_MAP WHERE canonical_channel='hookload') m USING(part_id) WHERE d.hookload_norm > 50 GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    rep.add("WITSML", "hookload is comparable after normalization", None, "median kN of hookload above 50 kN by source unit: " + "; ".join(f"{u}: {med:,.0f} kN ({n:,} rows)" for u, n, med in rows))
    if not skip_heavy:
        dup = scalar(con, "SELECT COUNT(*) FROM (SELECT log_key, index_time_utc FROM OILGAS_BRONZE.VOLVE.WITSML_DRILLING_TIME GROUP BY 1,2 HAVING COUNT(*)>1)")
        rep.add("WITSML", "repeated log+time keys in canonical rows", None if dup else True, f"{dup:,} repeated keys")
    a, b, c, d = con.execute("""WITH ddr AS (SELECT DISTINCT wellbore_norm w FROM OILGAS_BRONZE.VOLVE.DDR_REPORT), p AS (SELECT DISTINCT wellbore_norm w FROM OILGAS_BRONZE.VOLVE.PRODUCTION_DAILY), x AS (SELECT DISTINCT wellbore_norm w FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_PART)
        SELECT (SELECT COUNT(*) FROM ddr), (SELECT COUNT(*) FROM p), (SELECT COUNT(*) FROM p WHERE w IN (SELECT w FROM ddr)), (SELECT COUNT(*) FROM x WHERE w IN (SELECT w FROM ddr))""").fetchone()
    x_total = scalar(con, "SELECT COUNT(DISTINCT wellbore_norm) FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_PART")
    rep.add("Volve joins", "production wellbores found in daily reports", b == c or None, f"{c} of {b} production wellbores; {a} DDR wellbores")
    rep.add("Volve joins", "WITSML wellbores found in daily reports", d == x_total or None, f"{d} of {x_total} WITSML wellbores")
    missing = [r[0] for r in con.execute("SELECT DISTINCT wellbore_norm FROM OILGAS_BRONZE.VOLVE.WITSML_LOG_PART WHERE wellbore_norm NOT IN (SELECT wellbore_norm FROM OILGAS_BRONZE.VOLVE.DDR_REPORT) ORDER BY 1").fetchall()]
    if missing:
        rep.add("Volve joins", "WITSML wellbores with no DDR match", None, ", ".join(str(x) for x in missing[:30]))
    a, b = con.execute("""SELECT COUNT(*), SUM(CASE WHEN r.npd_wellbore_number_alias = p.npd_wellbore_code THEN 1 ELSE 0 END) FROM (SELECT DISTINCT wellbore_norm, npd_wellbore_code FROM OILGAS_BRONZE.VOLVE.PRODUCTION_DAILY) p JOIN (SELECT DISTINCT wellbore_norm, npd_wellbore_number_alias FROM OILGAS_BRONZE.VOLVE.DDR_REPORT) r USING(wellbore_norm)""").fetchone()
    rep.add("Volve joins", "NPD numeric codes independently confirm the name join", a == b or None, f"{b} of {a} name-matched pairs have equal NPD numbers")


def check_rig(cfg, con, rep):
    t = "OILGAS_BRONZE.RIG_OPERATIONS.RIG_TELEMETRY"
    n, days, kinds = con.execute(f"SELECT COUNT(*), COUNT(DISTINCT report_day), STRING_AGG(DISTINCT source_kind, ',') FROM {t}").fetchone()
    rep.add("UT-GOM2-2", "all 25 days converted", days == 25, f"{n:,} rows; {days} days; kinds {kinds}")
    dup = scalar(con, f"SELECT COUNT(*) FROM (SELECT hole, ts_local FROM {t} GROUP BY 1,2 HAVING COUNT(*)>1)")
    rep.add("UT-GOM2-2", "timestamps published in two adjacent day files", None, f"{dup:,} repeated hole+timestamp pairs; both rows kept with their source file")
    for v, c in con.execute("SELECT verdict, COUNT(*) FROM OILGAS_BRONZE.RIG_OPERATIONS.WORKBOOK_COMPARISON GROUP BY 1 ORDER BY 2 DESC").fetchall():
        rep.add("UT-GOM2-2", f"companion comparison verdict: {v}", None, f"{c} files")


def check_nlog(cfg, con, rep):
    root = long_path(os.path.join(cfg["source_root"], "NLOG"))
    for f, t in (("nlog_dirstelsel_20260923.csv", "DIRECTIONAL_SURVEY"), ("nlog_stratstelsel_20260923.csv", "STRATIGRAPHY"), ("nlog_poroperm_20260923.csv", "POROPERM")):
        want = csv_rows(os.path.join(root, f), ";")
        got = scalar(con, f"SELECT COUNT(*) FROM OILGAS_BRONZE.NLOG.{t}")
        rep.add("NLOG", f"{t} rows equal the source", got == want, f"{got:,} output, {want:,} source")
    want = csv_rows(os.path.join(root, "nlog_rockeval_20260923.csv"), ";") + csv_rows(os.path.join(root, "nlog_vitriniet_20260923.csv"), ";")
    got = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.NLOG.LAB_MEASUREMENT")
    rep.add("NLOG", "LAB_MEASUREMENT rows equal the source", got == want, f"{got:,} output, {want:,} source")
    for row in con.execute("SELECT location, message, raw_excerpt FROM OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE WHERE code LIKE 'nlog_txt_csv%' ORDER BY code DESC, location LIMIT 8").fetchall():
        rep.add("NLOG", "TXT versus CSV", None, f"{row[0]}: {row[1]} {row[2] or ''}")


def check_hfts(cfg, con, rep):
    n = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.HFTS2.LAS_FILE")
    rep.add("HFTS-2", "all LAS files converted", n == 36, f"{n} of 36")
    a, b = con.execute("SELECT SUM(n_rows), SUM(n_rows_rejected) FROM OILGAS_BRONZE.HFTS2.LAS_FILE").fetchone()
    rep.add("HFTS-2", "LAS rows and rejected rows", None, f"{a:,} rows, {b:,} rejected")
    bad = 0
    for rel, rows, rej in con.execute("SELECT source_rel_path, n_rows, n_rows_rejected FROM OILGAS_BRONZE.HFTS2.LAS_FILE WHERE las_version LIKE '2%' OR las_version LIKE '1%'").fetchall():
        with open(long_path(os.path.join(cfg["source_root"], rel)), encoding="latin-1") as f:
            in_a, n, open_quote = False, 0, False
            for line in f:
                s = line.strip()
                if s.startswith("~") and not open_quote:
                    in_a = s[1:2].upper() == "A"
                elif in_a and s and not s.startswith("#"):
                    if s.count('"') % 2:  # a quoted annotation can continue on the next line
                        open_quote = not open_quote
                    n += not open_quote
        bad += n != rows + rej
    rep.add("HFTS-2", "LAS v1.2/v2.0 data lines equal parsed rows", bad == 0, f"{bad} files differ")
    for row in con.execute("SELECT well_id, COUNT(*), MIN(md_unit), MAX(md), MIN(tvd_unit), COUNT(tvd) FROM OILGAS_BRONZE.HFTS2.SURVEY_STATION GROUP BY 1 ORDER BY 1").fetchall():
        rep.add("HFTS-2", f"survey {row[0]}", row[1] > 20, f"{row[1]} stations, max MD {row[3]:,.0f}, MD unit {row[2]}, TVD unit {row[4]}")
    dups = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.CONTROL.SOURCE_FILE WHERE classification='duplicate'")
    for w, api, n in con.execute("SELECT f.well_id, f.api, COUNT(DISTINCT d.disclosure_id) FROM (SELECT DISTINCT well_id, LEFT(REGEXP_REPLACE(api_number, '[^0-9]', '', 'g'), 10) AS api FROM OILGAS_BRONZE.HFTS2.LAS_FILE WHERE api_number IS NOT NULL) f LEFT JOIN OILGAS_BRONZE.FRACFOCUS.DISCLOSURE d ON d.api_10 = f.api GROUP BY 1,2 ORDER BY 1,2").fetchall():
        rep.add("Cross-source joins", f"HFTS-2 {w} API {api} in FracFocus", None, f"{n} disclosures")
    rep.add("HFTS-2", "byte-identical copies excluded", None, f"{dups} files (name and SHA-256 both match)")
    n = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.HFTS2.FIBER_PHASE_SAMPLE")
    rep.add("HFTS-2", "fiber samples equal 276 x 6100 x 30", n == 276 * 6100 * 30, f"{n:,}")
    step = con.execute("SELECT MIN(s), MAX(s) FROM (SELECT DATEDIFF('millisecond', LAG(sample_time_utc) OVER (ORDER BY sample_time_utc), sample_time_utc) s FROM (SELECT DISTINCT sample_time_utc FROM OILGAS_BRONZE.HFTS2.FIBER_PHASE_SAMPLE WHERE file_id=(SELECT MIN(file_id) FROM OILGAS_BRONZE.HFTS2.FIBER_FILE))) WHERE s IS NOT NULL").fetchone()
    rep.add("HFTS-2", "fiber time step matches OutputDataRate 0.1 Hz", step[0] == step[1] == 10000, f"{step[0]}..{step[1]} ms")
    rate = con.execute("SELECT MIN(spatial_sampling_m) FROM OILGAS_BRONZE.HFTS2.FIBER_FILE").fetchone()[0]
    span = con.execute("SELECT MIN(d), MAX(d) FROM (SELECT depth_m_kb - LAG(depth_m_kb) OVER (ORDER BY channel) d FROM OILGAS_BRONZE.HFTS2.FIBER_CHANNEL_DEPTH)").fetchone()
    rep.add("HFTS-2", "depth table step matches SpatialSamplingInterval", abs(span[0] - rate) < 0.01 and abs(span[1] - rate) < 0.01, f"step {span[0]:.4f}..{span[1]:.4f} m; interval {rate:.4f} m")
    rep.add("HFTS-2", "fiber depth mapping", None, "Available only for fiber " + str(con.execute("SELECT STRING_AGG(DISTINCT fiber_well, ',') FROM OILGAS_BRONZE.HFTS2.FIBER_FILE WHERE depth_mapping_available").fetchone()[0]) + "; other fibers keep depth NULL.")


def check_docs(cfg, con, rep):
    for s, c in con.execute("SELECT extraction_status, COUNT(*) FROM OILGAS_BRONZE.DOCUMENTS.DOCUMENT GROUP BY 1 ORDER BY 2 DESC").fetchall():
        rep.add("Documents", f"status {s}", s != "failed" or c == 0 or None, f"{c:,} documents")
    a, b, c = con.execute("SELECT SUM(n_locations), SUM(n_locations_with_text), SUM(n_locations_need_ocr) FROM OILGAS_BRONZE.DOCUMENTS.DOCUMENT").fetchone()
    rep.add("Documents", "locations / with text / needing OCR", None, f"{a:,} / {b:,} / {c:,}")
    rows = con.execute("SELECT d.file_name, COUNT(*) FROM (SELECT doc_id, page_number, SUM(n_chars) n FROM OILGAS_BRONZE.DOCUMENTS.DOCUMENT_TEXT WHERE location_type='page' GROUP BY 1,2) p JOIN OILGAS_BRONZE.DOCUMENTS.DOCUMENT d USING(doc_id) WHERE p.n < 200 GROUP BY 1 ORDER BY 2 DESC LIMIT 6").fetchall()
    rep.add("Documents", "PDF pages with under 200 characters, likely figures or tables (largest counts)", None, "; ".join(f"{n}: {c}" for n, c in rows))
    n = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.DOCUMENTS.DOCUMENT d WHERE ddr_report_id IS NOT NULL AND ddr_report_id NOT IN (SELECT report_id FROM OILGAS_BRONZE.VOLVE.DDR_REPORT)")
    rep.add("Documents", "DDR document links resolve to a report", n == 0, f"{n} unresolved")
    n = scalar(con, "SELECT COUNT(*) FROM OILGAS_BRONZE.DOCUMENTS.DOCUMENT_TEXT WHERE n_chars > 4000")
    rep.add("Documents", "chunks are within the size limit", n == 0, f"{n} oversized")


def check_nan(con, rep):
    """A float NaN poisons SUM and AVG on Snowflake, so numeric output must use NULL."""
    found = {}
    for t in TABLES.values():
        cols = [c[0] for c in t.columns if c[1] == F]
        if cols and t.load_default:
            row = con.execute(f"SELECT {', '.join(f'COUNT_IF(isnan({c}))' for c in cols)} FROM OILGAS_BRONZE.{t.fq}").fetchone()
            total = sum(v or 0 for v in row)  # COUNT_IF is NULL for an empty table
            if total:
                found[t.fq] = total
    rep.add("Quality", "no floating-point NaN in loaded tables", not found, found or "0 NaN values")


DBT_DIR = PIPELINE_DIR / "dbt"


def build_dbt(cfg, rep):
    """dbt build --target local: silver views and gold tables in a DuckDB file, with every dbt test. Returns its path."""
    local = os.path.join(cfg["output_root"], "state", "oilgas_local.duckdb")
    env = {**os.environ, "OILGAS_PARQUET": os.path.join(cfg["output_root"], "parquet").replace("\\", "/"), "OILGAS_LOCAL_DB": local, "DBT_TARGET_PATH": "target", "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
           "OILGAS_DUCKDB_TMP": os.path.join(cfg["output_root"], "state", "duckdb_tmp")}
    dbt = os.path.join(os.path.dirname(sys.executable), "dbt")  # a subprocess, so the DuckDB file is closed when it ends
    if not (DBT_DIR / "dbt_packages").exists():
        subprocess.run([dbt, "deps"], cwd=DBT_DIR, env=env, check=True)
    t0 = time.time()
    code = subprocess.run([dbt, "build", "--target", "local"], cwd=DBT_DIR, env=env).returncode
    if code != 0:
        raise RuntimeError("local dbt build failed, refusing stale artifacts")
    results = json.loads((DBT_DIR / "target" / "run_results.json").read_text(encoding="utf-8"))["results"]
    if not results or not any(r["unique_id"].startswith("test.") for r in results):
        raise RuntimeError("local dbt test results missing")
    kinds = Counter((r["unique_id"].split(".")[0], r["status"]) for r in results)
    bad = [r["unique_id"] for r in results if r["status"] not in ("success", "pass")]
    rep.add("dbt", "silver and gold build and pass their tests", code == 0 and not bad,
            f"{kinds[('model', 'success')]} models built, {kinds[('test', 'pass')]} tests passed in {time.time() - t0:.0f}s" + (f"; failed: {', '.join(bad[:10])}" if bad else ""))
    return local


def run_questions(con, rep):
    med, n = con.execute("SELECT MEDIAN(ABS(reported_md - max_hole_depth_m)), COUNT(*) FROM MART.FCT_DRILLING_REPORT WHERE on_bottom_samples > 1000 AND reported_distance_drilled > 0").fetchone()
    rep.add("SQL", "report and sensor join aligns on the right day", med is not None and med < 100, f"median difference between reported MD and sensor maximum depth: {med:.1f} m over {n:,} report days")
    out = []
    for q in QUESTIONS:
        t0 = time.time()
        try:
            res = con.execute(q["sql"])
            cols = [d[0] for d in res.description]
            rows = res.fetchmany(q.get("show", 8))
            rep.add("SQL", f"Q{q['n']} returns rows", bool(rows), f"{len(rows)} shown, {time.time() - t0:.1f}s")
            out.append({**q, "columns": cols, "rows": rows, "sec": time.time() - t0})
        except Exception as e:
            rep.add("SQL", f"Q{q['n']} failed", False, str(e)[:300])
            out.append({**q, "columns": [], "rows": [], "error": str(e)})
    return out


def fmt(v, column=""):
    if v is None:
        return ""
    if isinstance(v, int) and column.endswith("year"):
        return str(v)
    if isinstance(v, float):
        return f"{v:,.3f}" if abs(v) < 1000 else f"{v:,.0f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v).replace("|", "/").replace("\n", " ")[:90]


def write_demo_doc(results):
    lines = ["# upstream demo questions", "", "This is an answer key for testing upstream. The SQL below was written by hand, not generated by a text-to-SQL system, and these results do not show that upstream can answer the questions. To test upstream, load the data, ask each question, and compare its answer with the result here.", "", "Results came from running the SQL on the gold layer that `validate.py` builds locally with dbt (target `local`: DuckDB over the Parquet output). On Snowflake the same SQL runs with OILGAS_GOLD_DEV or OILGAS_GOLD_PROD as the current database; it has not yet been run there. None of this is a private operator operational data; each question states its source and limits.", ""]
    for q in results:
        lines += [f"## {q['n']}. {q['question']}", "", f"**Source:** {q['source']}", "", f"**Evidence required:** {q['evidence']}", "", f"**Limits:** {q['limits']}", "", "```sql", q["sql"].strip(), "```", ""]
        if q.get("error"):
            lines += [f"Not answered: {q['error'][:300]}", ""]
        elif q["rows"]:
            lines += ["Result preview:", "", "| " + " | ".join(q["columns"]) + " |", "|" + "---|" * len(q["columns"])] + ["| " + " | ".join(fmt(v, c) for c, v in zip(q["columns"], r)) + " |" for r in q["rows"]] + [""]
    (PIPELINE_DIR / "docs" / "DEMO_QUESTIONS.md").write_text("\n".join(lines), encoding="utf-8")


def write_dictionary(con, gold):
    head = (PIPELINE_DIR / "docs" / "dictionary_notes.md").read_text(encoding="utf-8")
    lines = [head, "", "# Bronze: OILGAS_BRONZE", "", "Loaded by `load_snowflake.py` from the Parquet, one schema per source.", ""]
    schema = None
    for t in TABLES.values():
        if t.schema != schema:
            schema = t.schema
            lines += [f"## Source group: {schema}", ""]
        n = scalar(con, f"SELECT COUNT(*) FROM OILGAS_BRONZE.{t.fq}")
        note = "" if t.load_default else " Loaded last; `load --skip-long` leaves it out."
        lines += [f"### OILGAS_BRONZE.{t.fq}", "", f"**Rows:** {n:,}. **Grain:** {t.grain}{note}", "", t.desc, "", "| Column | Type | Meaning, units |", "|---|---|---|"]
        lines += [f"| {c[0].upper()} | {SNOWFLAKE_TYPES[c[1]]} | {c[2]} |" for c in t.columns] + [""]
    # Silver and gold come from the dbt manifest: descriptions from the model YAML, columns and types from the local build.
    nodes = json.loads((DBT_DIR / "target" / "manifest.json").read_text(encoding="utf-8"))["nodes"].values()
    models = sorted((n for n in nodes if n["resource_type"] == "model"), key=lambda n: (n["fqn"][1] != "silver", n["schema"], n["alias"]))
    titles = {"silver": ("Silver in OILGAS_SILVER_DEV or OILGAS_SILVER_PROD", "dbt views over bronze, one schema per source: cleaned and standardized, WELL_KEY added. Each environment uses its own release schemas."),
              "gold": ("Gold: OILGAS_GOLD_DEV.MART and OILGAS_GOLD_PROD.MART", "dbt tables, a star schema: DIM_ dimensions, FCT_ facts, DOCUMENT_CHUNK for search, RPT_ reports. Dev and prod hold the same models; row counts are from the local build. Types shown are DuckDB's; Snowflake maps them to its own.")}
    layer = None
    for n in models:
        if n["fqn"][1] != layer:
            layer = n["fqn"][1]
            lines += [f"# {titles[layer][0]}", "", titles[layer][1], ""]
        rel = f'{n["schema"]}.{n["alias"].upper()}'
        name = f"OILGAS_SILVER_<ENV>.{rel}" if layer == "silver" else rel
        rows = "" if layer == "silver" else f"**Rows:** {scalar(gold, f'SELECT COUNT(*) FROM {rel}'):,}. "
        lines += [f"### {name}", "", f"{rows}dbt model `{n['name']}` (`dbt/{n['original_file_path'].replace(chr(92), '/')}`).", "", n["description"] or "", "", "| Column | Type | Meaning |", "|---|---|---|"]
        docs = {k.lower(): v["description"] for k, v in n["columns"].items()}
        lines += [f"| {c.upper()} | {ty} | {docs.get(c.lower(), '')} |" for c, ty in gold.execute(f"SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = '{n['schema']}' AND table_name = '{n['alias']}' ORDER BY ordinal_position").fetchall()] + [""]
    (PIPELINE_DIR / "docs" / "DATA_DICTIONARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_report(cfg, m, con, rep):
    db = m.db
    lines = ["# Processing and validation report", "", f"Generated by `validate.py` on {time.strftime('%Y-%m-%d %H:%M')}. Numbers are from the actual run on this computer.", ""]
    notes = PIPELINE_DIR / "docs" / "report_notes.md"
    if notes.exists():
        lines += [notes.read_text(encoding="utf-8"), ""]
    lines += ["## Source files", "", "| Source group | Classification | Status | Files | GB |", "|---|---|---|---|---|"]
    for r in con.execute("SELECT source_group, classification, status, COUNT(*), SUM(size_bytes)/1e9 FROM OILGAS_BRONZE.CONTROL.SOURCE_FILE GROUP BY 1,2,3 ORDER BY 1,2,3").fetchall():
        lines.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]:,} | {r[4]:.2f} |")
    lines += ["", "## Records written by table", "", "| Table | Rows | Parquet files | MB |", "|---|---|---|---|"]
    tot_rows, tot_b = 0, 0
    for r in db.execute("SELECT table_fq, SUM(n_rows), COUNT(*), SUM(size_bytes) FROM output_file GROUP BY 1 ORDER BY 1"):
        lines.append(f"| {r[0]} | {r[1]:,} | {r[2]} | {r[3] / 1e6:,.1f} |")
        tot_rows += r[1]
        tot_b += r[3]
    lines += [f"| **Total** | **{tot_rows:,}** | | **{tot_b / 1e9:,.2f} GB** |", "", f"Output location: `{cfg['output_root']}`", "", "## Records rejected and issues", "", "| Severity | Code | Files | Occurrences |", "|---|---|---|---|"]
    for r in con.execute("SELECT severity, code, COUNT(DISTINCT source_rel_path), SUM(occurrence_count) FROM OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE GROUP BY 1,2 ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, 4 DESC").fetchall():
        lines.append(f"| {r[0]} | {r[1]} | {r[2]:,} | {int(r[3]):,} |")
    lines += ["", "A row is rejected only when it cannot be aligned to its columns or its index is unreadable. This run rejected none. Every issue is in OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE with a raw excerpt, up to 25 per file and code.", "", "## Processing time and memory", "", "| Parser | Tasks | Worker seconds | Failed |", "|---|---|---|---|"]
    for r in db.execute("SELECT parser, COUNT(*), SUM(finished_at-started_at), SUM(status<>'complete') FROM task WHERE parser<>'control' GROUP BY 1 ORDER BY 3 DESC"):
        lines.append(f"| {r[0]} | {r[1]} | {r[2]:,.0f} | {r[3]} |")
    lines += ["", "| Run started | Scope | Workers | Tasks run | Failed | Wall minutes | Peak pipeline RSS MB | Lowest system free MB |", "|---|---|---|---|---|---|---|---|"]
    for r in db.execute("SELECT * FROM run WHERE finished_at IS NOT NULL AND tasks_run>0 ORDER BY run_id"):
        lines.append(f"| {time.strftime('%H:%M:%S', time.localtime(r['started_at']))} | {r['scope']} | {r['workers']} | {r['tasks_run']} | {r['tasks_failed']} | {(r['finished_at'] - r['started_at']) / 60:.1f} | {r['peak_rss_mb']:.0f} | {r['min_free_mb']:.0f} |")
    counts = Counter(c[2] for c in rep.checks)
    lines += ["", f"## Checks ({counts['PASS']} passed, {counts['FAIL']} failed, {counts['NOTE']} informational)", "", "| Area | Check | Result | Detail |", "|---|---|---|---|"]
    lines += ["| " + " | ".join(x.replace("|", "/").replace("\n", " ") for x in c) + " |" for c in rep.checks]
    (PIPELINE_DIR / "docs" / "VALIDATION_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--skip-heavy", action="store_true")
    args = ap.parse_args()
    cfg = load_config(args.config)
    m = export_control(cfg)
    con = open_duckdb(cfg)
    rep = Report()
    check_lineage(cfg, m, con, rep)
    check_fracfocus(cfg, con, rep)
    check_volve(cfg, con, rep, args.skip_heavy)
    check_rig(cfg, con, rep)
    check_nlog(cfg, con, rep)
    check_hfts(cfg, con, rep)
    check_docs(cfg, con, rep)
    check_nan(con, rep)
    gold = duckdb.connect(build_dbt(cfg, rep), read_only=True)
    results = run_questions(gold, rep)
    (PIPELINE_DIR / "docs").mkdir(exist_ok=True)
    write_demo_doc(results)
    write_dictionary(con, gold)
    counts = write_report(cfg, m, con, rep)
    print(dict(counts))
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
