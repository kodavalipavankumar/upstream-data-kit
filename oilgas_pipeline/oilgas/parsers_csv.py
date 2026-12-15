"""Streaming CSV parsers for FracFocus and NLOG, built on Arrow's incremental reader."""
from __future__ import annotations

import csv
import datetime as dt
import os
import re

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

from .common import name_key
from .schemas import NLOG_SPECS

FF_DATE = "%m/%d/%Y %I:%M:%S %p"


def _header(path, delimiter, encoding):
    with open(path, encoding=encoding, newline="") as f:
        return next(csv.reader(f, delimiter=delimiter))


def stream_strings(ctx, rel, delimiter=",", block=1 << 23):
    """Yield (record_batch, first_record_no) of all-text columns. Malformed rows go to the issue log."""
    path = ctx.src(rel)
    encoding = "utf-8-sig"
    names = _header(path, delimiter, encoding)
    state = {"rejected": 0}

    def on_invalid(row):
        state["rejected"] += 1
        ctx.issue("csv_wrong_field_count", rel, f"record~{row.number}", f"expected {row.expected_columns} fields, found {row.actual_columns}", row.text, "error")
        return "skip"

    opts = dict(
        read_options=pacsv.ReadOptions(use_threads=False, block_size=block, encoding="utf8"),
        parse_options=pacsv.ParseOptions(delimiter=delimiter, newlines_in_values=True, invalid_row_handler=on_invalid),
        convert_options=pacsv.ConvertOptions(column_types={n: pa.string() for n in names}, strings_can_be_null=True, null_values=[""]),
    )
    start = 1
    with pacsv.open_csv(path, **opts) as reader:
        for batch in reader:
            yield batch, start
            start += batch.num_rows
    return state


def numeric(arr, ctx, rel, name, start, decimal_comma=False):
    """Text column to float64. Fast path first; on failure, parse row by row and log each bad value."""
    s = pc.replace_substring(arr, ",", ".") if decimal_comma else arr
    try:
        values = s.cast(pa.float64())
    except pa.ArrowInvalid:
        out = []
        for i, v in enumerate(s.to_pylist()):
            try:
                out.append(None if v is None else float(v))
            except ValueError:
                out.append(None)
                ctx.issue("non_numeric_value", rel, f"record {start + i}, {name}", "Value could not be parsed and is NULL in the typed column.", v)
        values = pa.array(out, pa.float64())
    return pc.if_else(pc.is_nan(values), pa.scalar(None, pa.float64()), values)  # NaN would poison AVG and SUM


def by_dictionary(arr, fn, typ):
    """Apply fn to distinct values only: columns such as dates repeat heavily."""
    d = arr.dictionary_encode()
    return pa.array([fn(x) for x in d.dictionary.to_pylist()], typ).take(d.indices)


def _ff_date(s):
    try:
        return dt.datetime.strptime(s, FF_DATE).date()
    except (ValueError, TypeError):
        return None


def _bool(s):
    return {"true": True, "false": False}.get((s or "").strip().lower())


def _nlog_date(s, published):
    """dd-mm-yy. Python reads yy 00-68 as 20yy; a date after the file's publication date is the previous century."""
    try:
        d = dt.datetime.strptime(s.strip(), "%d-%m-%y").date()
    except (ValueError, AttributeError):
        return None
    return d.replace(year=d.year - 100) if d > published else d


def _rec_nos(n, start):
    return pa.array(np.arange(start, start + n, dtype=np.int64))


def _bad_parsed(ctx, rel, name, raw, parsed):
    """Log text that was present but did not parse, so a NULL cannot hide it."""
    bad = pc.and_(pc.is_valid(raw), pc.is_null(parsed))
    n = pc.sum(bad).as_py() or 0
    if n:
        ctx.issue("unparsed_date_or_flag", rel, name, f"{n} values could not be parsed in this batch; raw text is retained.", raw.filter(bad)[0].as_py())


def run_fracfocus(task, ctx):
    for rel in task["files"]:
        name = os.path.basename(rel)
        kind = "list" if name.startswith("DisclosureList") else "water" if name.startswith("WaterSource") else "registry"
        for batch, start in stream_strings(ctx, rel):
            c = lambda n: batch.column(n)
            num = lambda n: numeric(c(n), ctx, rel, n, start)
            n = batch.num_rows
            common = {"source_rel_path": pa.repeat(pa.scalar(rel), n), "source_record_no": _rec_nos(n, start)}
            if kind == "water":
                ctx.sink.add_arrow("FRACFOCUS.WATER_SOURCE", pa.table({"water_source_id": c("WaterSourceId"), "disclosure_id": c("DisclosureId"), "api_number": c("APINumber"), "state_name": c("StateName"), "county_name": c("CountyName"), "operator_name": c("OperatorName"), "well_name": c("WellName"), "description": c("Description"), "percent_of_water": num("Percent"), **common}))
            elif kind == "registry":
                msds = by_dictionary(c("IngredientMSDS"), _bool, pa.bool_())
                _bad_parsed(ctx, rel, "IngredientMSDS", c("IngredientMSDS"), msds)
                ctx.sink.add_arrow("FRACFOCUS.REGISTRY_INGREDIENT", pa.table({"disclosure_id": c("DisclosureId"), "purpose_id": c("PurposeId"), "ingredients_id": c("IngredientsId"), "trade_name": c("TradeName"), "supplier": c("Supplier"), "supplier_key": name_key(c("Supplier")), "purpose": c("Purpose"), "cas_number": c("CASNumber"), "ingredient_name": c("IngredientName"), "ingredient_common_name": c("IngredientCommonName"), "percent_high_additive": num("PercentHighAdditive"), "percent_hf_job": num("PercentHFJob"), "ingredient_comment": c("IngredientComment"), "ingredient_msds": msds, "mass_ingredient_lb": num("MassIngredient"), "claimant_company": c("ClaimantCompany"), **common}))
            else:
                start_d, end_d = by_dictionary(c("JobStartDate"), _ff_date, pa.date32()), by_dictionary(c("JobEndDate"), _ff_date, pa.date32())
                _bad_parsed(ctx, rel, "JobStartDate", c("JobStartDate"), start_d)
                _bad_parsed(ctx, rel, "JobEndDate", c("JobEndDate"), end_d)
                lengths = pc.utf8_length(c("APINumber"))
                bad_api = pc.fill_null(pc.not_equal(lengths, 14), True)
                for i in np.flatnonzero(bad_api.to_numpy(zero_copy_only=False)):
                    ctx.issue("api_not_14_digits", rel, f"record {start + int(i)}", "APINumber is not 14 characters; kept as written.", c("APINumber")[int(i)].as_py())
                fed, ind = by_dictionary(c("FederalWell"), _bool, pa.bool_()), by_dictionary(c("IndianWell"), _bool, pa.bool_())
                ctx.sink.add_arrow("FRACFOCUS.DISCLOSURE", pa.table({"disclosure_id": c("DisclosureId"), "job_start_date_raw": c("JobStartDate"), "job_start_date": start_d, "job_end_date_raw": c("JobEndDate"), "job_end_date": end_d, "api_number": c("APINumber"), "api_10": pc.utf8_slice_codeunits(c("APINumber"), 0, 10), "state_name": c("StateName"), "county_name": c("CountyName"), "operator_name": c("OperatorName"), "well_name": c("WellName"), "latitude": num("Latitude"), "longitude": num("Longitude"), "projection_raw": c("Projection"), "projection": pc.utf8_upper(c("Projection")), "tvd": num("TVD"), "total_base_water_volume_gal": num("TotalBaseWaterVolume"), "total_base_non_water_volume_gal": num("TotalBaseNonWaterVolume"), "ff_version": c("FFVersion"), "federal_well": fed, "indian_well": ind, **common}))


GAS_HEADER = {"SAMPLE_NR": "sample_nr", "ANALYSIS_TYPE": "analysis_type", "UWI": "uwi", "SHORT_NM": "short_nm", "FORMATION": "formation", "SAMPLE_TYPE": "sample_type", "OWNER": "owner", "LABORATORY": "laboratory", "SAMPLING_DATE": "sampling_date_raw", "ANALYSIS_DATE": "analysis_date_raw", "GAS_COMP_TYPE": "gas_comp_type", "REMARKS": "remarks"}
GAS_NOT_COMPONENT = set(GAS_HEADER) | {"UPPER_DEPTH", "LOWER_DEPTH", "SAMPLE_NUM", "TRANS_VEHICLE_CD", "LAB_SAMPLE_ID", "STANDARDS", "LAB_REPORT", "SOURCE", "CONFIDENTIALITY_BLN"}


_GAS_KINDS = [  # first match wins; see the component_kind column comment
    ("undocumented", r".*#$"),
    ("isotope", r"DELTA_.*"),
    ("gas_property", r"(DENSITY|DGH|WDGH|WGH|SG_TO_AIR|RDGM)(_.*)?"),
    ("group_total", r"C\d+(PLUS)?|[ACP]C\d+|C8[ACP]C8|NON_N_.*|TOTAL_.*|OTHER_COMPONENTS|XYLENE"),
]


def gas_component_kind(name):
    return next((k for k, rx in _GAS_KINDS if re.fullmatch(rx, name)), "species")


def _split_unit(p):
    if p is None:
        return (None, None)
    m = re.match(r"^(.*?)\s*\[(.+)\]\s*$", p) or re.match(r"^(.*?)\s+-\s+(\S+)\s*$", p)
    return (m.group(1), m.group(2)) if m else (p, None)


def run_nlog(task, ctx):
    for rel in task["files"]:
        stem = re.sub(r"_\d{8}\.csv$", "", os.path.basename(rel))
        published = dt.datetime.strptime(re.search(r"_(\d{8})\.csv$", rel)[1], "%Y%m%d").date()
        nlog_date = lambda s: _nlog_date(s, published)  # noqa: E731
        for batch, start in stream_strings(ctx, rel, delimiter=";"):
            n = batch.num_rows
            c = lambda name: batch.column(name)
            common = {"source_rel_path": pa.repeat(pa.scalar(rel), n), "source_record_no": _rec_nos(n, start)}
            if stem in NLOG_SPECS:
                table, _grain, spec = NLOG_SPECS[stem]
                cols = {}
                for name, kind in spec:
                    if kind == "n":
                        cols[name.lower()] = numeric(c(name), ctx, rel, name, start, decimal_comma=True)
                    elif kind == "d":
                        cols[name.lower() + "_raw"] = c(name)
                        cols[name.lower()] = by_dictionary(c(name), nlog_date, pa.date32())
                        _bad_parsed(ctx, rel, name, c(name), cols[name.lower()])
                    else:
                        cols[name.lower()] = c(name)
                if table == "POROPERM":
                    cols["lab_key"] = name_key(c("LAB"))
                ctx.sink.add_arrow(f"NLOG.{table}", pa.table({**cols, **common}))
            elif stem in ("nlog_rockeval", "nlog_vitriniet"):
                d = c("PARAMETER_AND_UNIT").dictionary_encode()
                parts = [_split_unit(x) for x in d.dictionary.to_pylist()]
                ctx.sink.add_arrow("NLOG.LAB_MEASUREMENT", pa.table({"measurement_kind": pa.repeat(pa.scalar("rock_eval" if "rockeval" in stem else "vitrinite"), n), "sample_nr": c("SAMPLE_NR"), "nitg_nr": c("NITG_NR"), "uwi": c("UWI"), "short_nm": c("SHORT_NM"), "top_depth": numeric(c("TOP_DEPTH"), ctx, rel, "TOP_DEPTH", start, True), "bottom_depth": numeric(c("BOTTOM_DEPTH"), ctx, rel, "BOTTOM_DEPTH", start, True), "sample_type_nm": c("SAMPLE_TYPE_NM"), "measurement_nr": c("MEASUREMENT_NR"), "measured_value_nr": c("MEASURED_VALUE_NR"), "parameter_and_unit": c("PARAMETER_AND_UNIT"), "parameter": pa.array([p[0] for p in parts], pa.string()).take(d.indices), "unit_parsed": pa.array([p[1] for p in parts], pa.string()).take(d.indices), "value_raw": c("VALUE"), "value": numeric(c("VALUE"), ctx, rel, "VALUE", start, True), "exec_organisation": c("EXEC_ORGANISATION"), "measurement_date_raw": c("MEASUREMENT_DATE"), "quality_label": c("QUALITY_LABEL"), "remark": c("REMARK"), "prescription": c("PRESCRIPTION"), "apparatus_nm": c("APPARATUS_NM"), **common}))
            elif stem == "nlog_gascompos":
                dates = {}
                for name in ("SAMPLING_DATE", "ANALYSIS_DATE"):
                    dates[name.lower()] = by_dictionary(c(name), nlog_date, pa.date32())
                    _bad_parsed(ctx, rel, name, c(name), dates[name.lower()])
                ctx.sink.add_arrow("NLOG.GAS_COMPOSITION_SAMPLE", pa.table({**{v: c(k) for k, v in GAS_HEADER.items()}, **dates, "upper_depth": numeric(c("UPPER_DEPTH"), ctx, rel, "UPPER_DEPTH", start, True), "lower_depth": numeric(c("LOWER_DEPTH"), ctx, rel, "LOWER_DEPTH", start, True), **common}))
                rows = []
                ids = c("SAMPLE_NR").to_pylist()
                for name in batch.schema.names:
                    if name in GAS_NOT_COMPONENT:
                        continue
                    kind = gas_component_kind(name)
                    vals = c(name).to_pylist()
                    for i, v in enumerate(vals):
                        if v is None:
                            continue
                        try:
                            f = float(v.replace(",", "."))
                        except ValueError:
                            f = None
                            ctx.issue("non_numeric_value", rel, f"record {start + i}, {name}", "Value kept in value_raw only.", v)
                        rows.append({"sample_nr": ids[i], "component": name, "component_kind": kind, "value": f, "value_raw": v, "source_rel_path": rel, "source_record_no": start + i})
                ctx.sink.add("NLOG.GAS_COMPOSITION_VALUE", rows)
            else:
                ctx.issue("unknown_layout", rel, "", "No parser specification for this NLOG file.", severity="error")
                break


def run_nlog_compare(task, ctx):
    """Compare the TXT and CSV survey files field by field. Equal size does not imply equal content."""
    txt, csv_rel = task["files"]
    with open(ctx.src(csv_rel), encoding="utf-8-sig", newline="") as fa, open(ctx.src(txt), encoding="utf-8-sig", newline="") as fb:
        ra, rb = csv.reader(fa, delimiter=";"), csv.reader(fb, delimiter="\t")
        header = next(ra)
        if header != next(rb):
            ctx.issue("nlog_txt_header_differs", txt, "header", "TXT header differs from CSV.", severity="error")
        n, diff_rows = 0, 0
        for a, b in zip(ra, rb, strict=False):
            n += 1
            if a != b:
                diff_rows += 1
                cols = [header[i] for i in range(min(len(a), len(b))) if a[i] != b[i]]
                ctx.issue("nlog_txt_csv_value_differs", txt, f"record {n}", f"Columns differ: {cols}. CSV was loaded; which file is correct cannot be determined locally.", f"csv={[a[header.index(x)] for x in cols]} txt={[b[header.index(x)] for x in cols]} well={a[2] if len(a) > 2 else ''}", "error")
    ctx.issue("nlog_txt_csv_compared", txt, "", f"Compared {n} records with the CSV; {diff_rows} records differ. The TXT is not an exact duplicate and is not loaded.", severity="info")
