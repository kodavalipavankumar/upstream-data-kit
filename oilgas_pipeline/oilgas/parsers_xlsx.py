"""Excel-based sources: Volve production and UT-GOM2-2 rig telemetry. Macros are never executed."""
from __future__ import annotations

import datetime as dt
import os
import re
from zipfile import BadZipFile

import openpyxl

from .common import clean, norm_wellbore, to_float
from .schemas import RIG_COLUMNS


def open_wb(path):
    return openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)


def _s(v):
    return None if v is None else clean(str(v))


def _null_text(v):
    return None if v is None or (isinstance(v, str) and v.strip().upper() == "NULL") else v


def _cell_float(ctx, rel, loc, v):
    try:
        return to_float(_null_text(v))
    except ValueError:
        ctx.issue("non_numeric_value", rel, loc, "Non-numeric cell; NULL in the typed column.", v)
        return None


DAILY_TEXT = {"WELL_BORE_CODE": "wellbore_code", "NPD_WELL_BORE_CODE": "npd_wellbore_code", "NPD_WELL_BORE_NAME": "npd_wellbore_name", "NPD_FIELD_CODE": "npd_field_code", "NPD_FIELD_NAME": "npd_field_name", "NPD_FACILITY_CODE": "npd_facility_code", "NPD_FACILITY_NAME": "npd_facility_name", "AVG_CHOKE_UOM": "avg_choke_uom", "FLOW_KIND": "flow_kind", "WELL_TYPE": "well_type"}
DAILY_NUM = {"ON_STREAM_HRS": "on_stream_hrs", "AVG_DOWNHOLE_PRESSURE": "avg_downhole_pressure", "AVG_DOWNHOLE_TEMPERATURE": "avg_downhole_temperature", "AVG_DP_TUBING": "avg_dp_tubing", "AVG_ANNULUS_PRESS": "avg_annulus_press", "AVG_CHOKE_SIZE_P": "avg_choke_size_p", "AVG_WHP_P": "avg_whp_p", "AVG_WHT_P": "avg_wht_p", "DP_CHOKE_SIZE": "dp_choke_size", "BORE_OIL_VOL": "bore_oil_vol", "BORE_GAS_VOL": "bore_gas_vol", "BORE_WAT_VOL": "bore_wat_vol", "BORE_WI_VOL": "bore_wi_vol"}


def run_volve_production(task, ctx):
    rel = task["files"][0]
    wb = open_wb(ctx.src(rel))
    try:
        ws = wb["Daily Production Data"]
        it = ws.iter_rows(values_only=True)
        head = [_s(h) for h in next(it)]
        unknown = set(head) - set(DAILY_TEXT) - set(DAILY_NUM) - {"DATEPRD"}
        if unknown:
            ctx.issue("unexpected_column", rel, ws.title, f"Unmapped columns: {sorted(unknown)}", severity="error")
        pos = {h: i for i, h in enumerate(head)}
        for rno, r in enumerate(it, start=2):
            if all(v is None for v in r):
                continue
            d = r[pos["DATEPRD"]]
            row = {"prod_date": d.date() if isinstance(d, dt.datetime) else None, "source_sheet": ws.title, "source_row": rno, "source_rel_path": rel}
            if row["prod_date"] is None:
                ctx.issue("unparsed_date", rel, f"{ws.title}!{rno}", "DATEPRD is not a date.", d, "error")
            row.update({c: _s(r[pos[k]]) for k, c in DAILY_TEXT.items()})
            row.update({c: _cell_float(ctx, rel, f"{ws.title}!{k}{rno}", r[pos[k]]) for k, c in DAILY_NUM.items()})
            row["wellbore_norm"] = norm_wellbore(row["npd_wellbore_name"])
            ctx.sink.add("VOLVE.PRODUCTION_DAILY", [row])
        ws = wb["Monthly Production Data"]
        it = ws.iter_rows(values_only=True)
        head = [_s(h) for h in next(it)]
        unit_row = [_s(u) for u in next(it)]
        expected = {"On Stream": "hrs", "Oil": "Sm3", "Gas": "Sm3", "Water": "Sm3", "GI": "Sm3", "WI": "Sm3"}
        for h, u in zip(head, unit_row):
            if h in expected and u != expected[h]:
                ctx.issue("unit_row_changed", rel, ws.title, f"{h} declares {u}, expected {expected[h]}.", severity="error")
        p = {h: i for i, h in enumerate(head)}
        mapping = {"On Stream": "on_stream_hrs", "Oil": "oil_sm3", "Gas": "gas_sm3", "Water": "water_sm3", "GI": "gi_sm3", "WI": "wi_sm3"}
        for rno, r in enumerate(it, start=3):
            if r[p["Wellbore name"]] is None and r[p["Year"]] is None:
                continue
            if r[p["Wellbore name"]] is None:  # the sheet ends with an aggregate rows block without well names
                ctx.issue("excluded_summary_row", rel, f"{ws.title}!{rno}", "Row has values but no wellbore name; excluded as a sheet total.", [v for v in r if v is not None][:6], "info")
                continue
            row = {"wellbore_name": _s(r[p["Wellbore name"]]), "npd_code": _s(r[p["NPDCode"]]), "prod_year": None if r[p["Year"]] is None else int(r[p["Year"]]), "prod_month": None if _null_text(r[p["Month"]]) is None else int(r[p["Month"]]), "source_sheet": ws.title, "source_row": rno, "source_rel_path": rel}
            row["wellbore_norm"] = norm_wellbore(row["wellbore_name"])
            row.update({c: _cell_float(ctx, rel, f"{ws.title}!{k}{rno}", r[p[k]]) for k, c in mapping.items()})
            ctx.sink.add("VOLVE.PRODUCTION_MONTHLY", [row])
    finally:
        wb.close()


def _norm_header(h):
    h = re.sub(r"\s+", " ", str(h)).strip().lower()
    return h.replace("topdrive", "top drive").replace("weight on bit driller", "weight on bit driller")


def _combine_ts(date_cell, time_cell):
    """Handle the three published layouts: datetime+time, text date+time, and one combined text cell."""
    if isinstance(date_cell, str):
        t = date_cell.strip()
        if len(t) > 10:
            return dt.datetime.strptime(t, "%m/%d/%Y %H:%M:%S")
        date_cell = dt.datetime.strptime(t, "%m/%d/%Y")
    if not isinstance(date_cell, dt.datetime):
        raise ValueError(f"unexpected date cell {date_cell!r}")
    if time_cell is None:
        return date_cell
    if isinstance(time_cell, dt.datetime):
        time_cell = time_cell.time()
    if isinstance(time_cell, str):
        time_cell = dt.datetime.strptime(time_cell.strip(), "%H:%M:%S").time()
    if not isinstance(time_cell, dt.time):
        raise ValueError(f"unexpected time cell {time_cell!r}")
    return dt.datetime.combine(date_cell.date(), time_cell)


def read_rig_workbook(path, ctx, rel):
    """Yield (excel_row, ts, raw, {col: value}) plus header info via the first yielded item."""
    wb = open_wb(path)
    try:
        ws = wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        head = list(next(it))
        norm = [None if h is None else _norm_header(h) for h in head]
        date_pos = norm.index("date")
        time_pos = norm.index("time") if "time" in norm else None
        cols = {}
        for i, h in enumerate(norm):
            if i in (date_pos, time_pos) or h is None:
                continue
            if h in RIG_COLUMNS:
                cols[i] = RIG_COLUMNS[h][0]
            else:
                ctx.issue("rig_unmapped_column", rel, h, "Column has no mapping and was not converted.", severity="error")
        yield {"sheet": ws.title, "columns": sorted(cols.values())}
        for rno, r in enumerate(it, start=2):
            d = r[date_pos] if len(r) > date_pos else None
            if d is None:
                continue
            t = r[time_pos] if time_pos is not None and len(r) > time_pos else None
            try:
                ts = _combine_ts(d, t)
            except ValueError as e:
                ctx.issue("rig_bad_timestamp", rel, f"row {rno}", str(e), f"{d!r} {t!r}", "error")
                continue
            vals = {}
            for i, c in cols.items():
                v = r[i] if i < len(r) else None
                vals[c] = _cell_float(ctx, rel, f"{c} row {rno}", v)
            yield rno, ts, f"{d} {t}" if t is not None else str(d), vals
    finally:
        wb.close()


def _hole_and_day(rel):
    parts = rel.replace("\\", "/").split("/")
    day = dt.datetime.strptime(parts[1], "%Y_%m_%d").date()
    m = re.search(r"(H00\d)", os.path.basename(rel))
    return (m[1] if m else None), day


def run_rig_telemetry(task, ctx):
    rel = task["files"][0]
    kind = task["params"]["source_kind"]
    hole, day = _hole_and_day(rel)
    gen = read_rig_workbook(ctx.src(rel), ctx, rel)
    info = next(gen)
    if hole and hole not in info["sheet"] and re.search(r"H00\d", info["sheet"]):
        ctx.issue("rig_sheet_hole_label_conflict", rel, info["sheet"], f"Sheet title names a different hole than file name {hole}. The file name and folder sequence were used.")
    if kind == "plots_copy_fallback":
        ctx.issue("rig_fallback_copy_used", rel, "", task["params"].get("note", ""), severity="warning")
    if kind == "data_draft":
        ctx.issue("rig_draft_used", rel, "", "The only workbook under Data for this day is marked draft; it is loaded and flagged by source_kind.")
    wrong_day = 0
    batch = []
    for rno, ts, raw, vals in gen:
        if ts.date() != day:
            wrong_day += 1
        batch.append({"expedition": "UT-GOM2-2", "site": "Walker Ridge 313", "hole": hole, "report_day": day, "ts_local": ts, "ts_raw": raw, **vals, "source_kind": kind, "source_sheet": info["sheet"], "source_row": rno, "source_rel_path": rel})
        if len(batch) >= 20000:
            ctx.sink.add("RIG_OPERATIONS.RIG_TELEMETRY", batch)
            batch = []
    ctx.sink.add("RIG_OPERATIONS.RIG_TELEMETRY", batch)
    if wrong_day:
        ctx.issue("rig_timestamp_outside_day", rel, "", f"{wrong_day} rows fall outside folder day {day}.")


def _read_txt_export(path):
    """TXT exports use tab-delimited columns, combined timestamps and padded numbers."""
    with open(path, encoding="utf-8", errors="replace") as f:
        head = f.readline().rstrip("\r\n").split("\t")
        norm = [_norm_header(h) if h.strip() else None for h in head]
        cols = {i: RIG_COLUMNS[h][0] for i, h in enumerate(norm) if h in RIG_COLUMNS}
        rows = {}
        for line in f:
            p = line.rstrip("\r\n").split("\t")
            if len(p) < 2 or not p[0].strip():
                continue
            ts = dt.datetime.strptime(p[0].strip(), "%m/%d/%Y %H:%M:%S")
            rows[ts] = {c: to_float(p[i]) if i < len(p) else None for i, c in cols.items()}
    return rows, sorted(cols.values())


def run_rig_compare(task, ctx):
    companion, original = task["files"]
    kind = "txt_export" if companion.lower().endswith(".txt") else "plots_copy"
    _hole, day = _hole_and_day(companion)
    row = {"report_day": day, "original_rel_path": original, "companion_rel_path": companion, "companion_kind": kind}
    try:
        gen = read_rig_workbook(ctx.src(original), ctx, original)
        o_info = next(gen)
        orig = {ts: vals for _r, ts, _raw, vals in gen}
    except (BadZipFile, KeyError, ValueError) as e:
        ctx.issue("rig_original_unreadable", original, "", f"{type(e).__name__}: {e}", severity="error")
        ctx.sink.add("RIG_OPERATIONS.WORKBOOK_COMPARISON", [{**row, "verdict": "original_unreadable"}])
        return
    if kind == "txt_export":
        comp, c_cols = _read_txt_export(ctx.src(companion))
    else:
        gen = read_rig_workbook(ctx.src(companion), ctx, companion)
        c_cols = next(gen)["columns"]
        comp = {ts: vals for _r, ts, _raw, vals in gen}
    common = orig.keys() & comp.keys()
    shared = sorted(set(o_info["columns"]) & set(c_cols))
    diff_cols, cells, diffs = set(), 0, 0
    for ts in common:
        a, b = orig[ts], comp[ts]
        for c in shared:
            cells += 1
            x, y = a.get(c), b.get(c)
            if (x is None) != (y is None) or (x is not None and abs(x - y) > 1e-6 + 1e-9 * abs(x)):
                diffs += 1
                diff_cols.add(c)
    n_o, n_c = len(orig), len(comp)
    verdict = "partial_overlap" if len(common) < max(n_o, n_c) * 0.99 else ("values_differ" if diffs else "same_values")
    ctx.sink.add("RIG_OPERATIONS.WORKBOOK_COMPARISON", [{**row, "n_rows_original": n_o, "n_rows_companion": n_c, "n_common_timestamps": len(common), "n_cells_compared": cells, "n_cells_different": diffs, "columns_only_in_companion": ",".join(sorted(set(c_cols) - set(o_info["columns"]))) or None, "columns_with_differences": ",".join(sorted(diff_cols)) or None, "verdict": verdict}])
