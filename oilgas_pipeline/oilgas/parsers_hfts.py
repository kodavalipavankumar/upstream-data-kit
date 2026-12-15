"""HFTS-2: LAS logs, surveys, fracture maps, rock properties and low-frequency DAS."""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re

import h5py
import numpy as np
import pyarrow as pa
import xlrd

from .common import clean, short_hash, to_float
from .parsers_csv import numeric, stream_strings
from .parsers_xlsx import open_wb

WELL_FROM_DIR = {"boxwood-2h-test-well": "B2H", "boxwood-3h-test-well": "B3H", "boxwood-4h-test-well": "B4H", "boxwood-5ph-vertical-obs-well": "B5PH", "boxwood-6s-slant-core-well": "B6S"}


def well_id(rel):
    for p in rel.replace("\\", "/").split("/"):
        if p in WELL_FROM_DIR:
            return WELL_FROM_DIR[p]
        if re.fullmatch(r"B\d(H|PH|S)", p):
            return p
    return None


def parse_las_line(s):
    """Parse 'MNEM.UNIT VALUE : DESC'. The first dot separates the mnemonic; the last colon the description."""
    head, _, desc = s.rpartition(":") if ":" in s else (s, "", "")
    mnem, _, rest = head.partition(".")
    if rest[:1] in (" ", "\t", ""):
        unit, value = "", rest
    else:
        parts = rest.split(None, 1)
        unit, value = parts[0], parts[1] if len(parts) > 1 else ""
    return mnem.strip(), unit.strip(), value.strip(), desc.strip()


def _split_data(line, dlm):
    if dlm == "COMMA":
        return next(csv.reader([line]))
    if dlm == "TAB":
        return line.split("\t")
    if '"' not in line:
        return line.split()
    return [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', line)]


def _section_kind(name):
    n = name.lstrip("~").strip().lower()
    head = n.split("|")[0].strip()
    if head.startswith("a") or head.endswith("_data") or head == "ascii":
        return "data"
    if head.startswith("c") and "core" not in head or head.endswith("_definition"):
        return "curve"
    return "param"


def _las_key(name):
    return re.split(r"_(data|definition)", name.lstrip("~").split("|")[0].strip().lower())[0]


def run_las(task, ctx):
    rel = task["files"][0]
    fid = short_hash(rel)
    kv, curves_by_key, n_rows, n_rej, cur = {}, {}, 0, 0, None
    stats = {}
    buf = []
    null_str = {"", "NaN", "nan"}
    null_num = None
    dlm = "SPACE"
    data_key = None
    continued = None

    def flush():
        nonlocal buf
        if buf:
            ctx.sink.add("HFTS2.LAS_VALUE", buf)
            buf = []

    with open(ctx.src(rel), encoding="latin-1", newline="") as f:
        section, kind = None, None
        for raw in f:
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            if continued is not None:  # a quoted annotation can continue on the next physical line
                s, continued = continued + " " + s, None
            elif s.startswith("~"):
                section, kind = s, _section_kind(s)
                if kind == "data":
                    data_key = _las_key(s)
                    if data_key not in curves_by_key and len(curves_by_key) == 1:
                        data_key = next(iter(curves_by_key))
                    if data_key not in curves_by_key:
                        ctx.issue("las_data_without_definition", rel, section, "Data section has no matching definition; skipped.", severity="error")
                        kind = "skip"
                    else:
                        if data_key not in stats:
                            stats[data_key] = [{"n": 0, "t": 0, "min": None, "max": None} for _ in curves_by_key[data_key]]
                        cur = curves_by_key[data_key]
                continue
            if kind == "param" or kind == "curve":
                mnem, unit, value, desc = parse_las_line(s)
                if kind == "curve":
                    curves_by_key.setdefault(_las_key(section), []).append((mnem, unit, value, desc))
                else:
                    name = section.lstrip("~").strip()[:60]
                    ctx.sink.add("HFTS2.LAS_PARAMETER", [{"las_file_id": fid, "section": name, "mnemonic": mnem, "unit": unit or None, "param_value": value or None, "description": desc or None}])
                    kv.setdefault(mnem.upper(), (value, unit))
                    if mnem.upper() == "NULL":
                        null_num = to_float(value, nulls={""}) if re.fullmatch(r"[-+0-9.eE ]+", value or "") else None
                    if mnem.upper() == "DLM" and value:
                        dlm = value.upper()
            elif kind == "data":
                if "WRAP" in kv and kv["WRAP"][0].upper().startswith("Y"):
                    ctx.issue("las_wrapped", rel, "", "Wrapped LAS is not supported; file skipped.", severity="error")
                    ctx.failed.append(rel)
                    return
                if s.count('"') % 2:
                    continued = s
                    continue
                vals = _split_data(s, dlm)
                if len(vals) != len(cur):
                    n_rej += 1
                    ctx.issue("las_wrong_field_count", rel, f"data record {n_rows + n_rej}", f"expected {len(cur)}, found {len(vals)}", s, "error")
                    continue
                n_rows += 1
                try:
                    idx = float(vals[0])
                except ValueError:
                    idx = None
                for i, tok in enumerate(vals):
                    st = stats[data_key][i]
                    tok = tok.strip()
                    if tok in null_str:
                        continue
                    try:
                        v = float(tok)
                    except ValueError:
                        st["n"] += 1
                        st["t"] += 1
                        buf.append({"las_file_id": fid, "data_section": data_key, "record_no": n_rows, "index_value": idx, "mnemonic": cur[i][0], "value_text": tok})
                        continue
                    if null_num is not None and v == null_num:
                        continue
                    st["n"] += 1
                    st["min"] = v if st["min"] is None else min(st["min"], v)
                    st["max"] = v if st["max"] is None else max(st["max"], v)
                    if i:
                        buf.append({"las_file_id": fid, "data_section": data_key, "record_no": n_rows, "index_value": idx, "mnemonic": cur[i][0], "value": v})
                if len(buf) >= 100_000:
                    flush()
    if continued is not None:
        n_rej += 1
        ctx.issue("las_unterminated_quote", rel, f"data record {n_rows + n_rej}", "Data ended inside a quoted value.", continued, "error")
    flush()
    def get(k):
        return (kv.get(k) or ("", ""))[0] or None

    def num(k):
        return _maybe(get(k))

    first_key = next(iter(curves_by_key), None)
    defs = curves_by_key.get(first_key, [])
    for key, cs in curves_by_key.items():
        ctx.sink.add("HFTS2.LAS_CURVE", [{"las_file_id": fid, "position": i, "mnemonic": c[0], "unit": c[1] or None, "api_code": c[2] or None, "description": c[3] or None, "n_values": stats.get(key, [{}] * len(cs))[i].get("n"), "n_text_values": stats.get(key, [{}] * len(cs))[i].get("t"), "value_min": stats.get(key, [{}] * len(cs))[i].get("min"), "value_max": stats.get(key, [{}] * len(cs))[i].get("max")} for i, c in enumerate(cs)])
    api = next((get(k) for k in ("API", "APIN", "UWI") if get(k)), None)
    if get("VERS") is None:
        ctx.issue("las_missing_version", rel, "", "No VERS parameter.")
    if not defs:
        ctx.issue("las_no_curves", rel, "", "No curve section found.", severity="error")
        ctx.failed.append(rel)
    ctx.sink.add("HFTS2.LAS_FILE", [{"las_file_id": fid, "file_name": os.path.basename(rel), "las_version": get("VERS"), "wrap": get("WRAP"), "delimiter": dlm, "null_value": get("NULL"), "well_name": get("WELL"), "company": get("COMP") or get("COMPANY"), "service_company": get("SRVC"), "log_date": get("DATE"), "start_index": num("STRT"), "stop_index": num("STOP"), "step": num("STEP"), "index_unit": (kv.get("STRT") or ("", ""))[1] or None, "index_mnemonic": defs[0][0] if defs else None, "n_curves": len(defs), "n_rows": n_rows, "n_rows_rejected": n_rej, "is_revised": "REVISED" in rel.upper(), "well_id": well_id(rel), "api_number": api, "source_rel_path": rel}])


def _maybe(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _sheets(path):
    """Yield (sheet_name, rows) for any workbook format. Macros in .xlsm are not executed."""
    if path.lower().endswith(".xls"):
        wb = xlrd.open_workbook(path, on_demand=True, logfile=open(os.devnull, "w"))
        try:
            for name in wb.sheet_names():
                sh = wb.sheet_by_name(name)
                yield name, [sh.row_values(i) for i in range(sh.nrows)]
        finally:
            wb.release_resources()
    else:
        wb = open_wb(path)
        try:
            for ws in wb.worksheets:
                if ws.sheet_state == "visible":
                    yield ws.title, [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()


MD = re.compile(r"^\s*(md|m\.?d\.?|measured\s*depth|meas\.?\s*depth|depth|survey\s*depth)\b", re.I)
INC = re.compile(r"\binc|\bincl", re.I)
AZI = re.compile(r"\baz|drift\s*dir", re.I)
TVD = re.compile(r"\btvd\b|true\s*vert", re.I)


def _header_positions(rows, i):
    """Return column positions when row i is a survey header. A label may span this row and the one above."""
    cur = [c if isinstance(c, str) else "" for c in rows[i]]
    above = [c if isinstance(c, str) else "" for c in rows[i - 1]] if i else []
    combo = [f"{above[j] if j < len(above) else ''} {c}".strip() for j, c in enumerate(cur)]

    def find(rx):
        return next((j for j in range(len(cur)) if rx.search(cur[j]) or rx.search(combo[j])), None)

    md, inc, azi = next((j for j in range(len(cur)) if MD.search(cur[j])), None), find(INC), find(AZI)
    return None if None in (md, inc, azi) else {"md": md, "inc": inc, "azi": azi, "tvd": find(TVD), "labels": combo}


def _unit(label, nextcell):
    m = re.search(r"[\(\[]\s*([^)\]]+?)\s*[\)\]]", str(label))
    if m:
        return m.group(1)
    t = clean(str(nextcell)) if isinstance(nextcell, str) else None
    return t if t and len(t) <= 8 and not re.search(r"\d", t) else None


def run_hfts_survey(task, ctx):
    rel = task["files"][0]
    found = False
    for sheet, rows in _sheets(ctx.src(rel)):
        pos, hdr, out = None, None, []

        def unit_at(col):
            if col is None:
                return None
            units = rows[hdr + 1] if hdr + 1 < len(rows) else []
            return _unit(pos["labels"][col], units[col] if col < len(units) else None)

        for j, r in enumerate(rows):
            found_header = _header_positions(rows, j)
            if found_header:  # a sheet can hold several tables, such as tie-in then survey
                pos, hdr = found_header, j
                continue
            if pos is None:
                continue
            def cell(i):
                return r[i] if i is not None and i < len(r) else None

            try:
                md, inc, azi = to_float(cell(pos["md"])), to_float(cell(pos["inc"])), to_float(cell(pos["azi"]))
                tvd = to_float(cell(pos["tvd"]))
            except (ValueError, TypeError):
                continue
            if md is None or inc is None or azi is None:
                continue
            out.append({"survey_source": os.path.basename(rel), "sheet_name": sheet, "header_row": hdr + 1, "source_row": j + 1, "md": md, "md_unit": unit_at(pos["md"]), "inclination_deg": inc, "azimuth_deg": azi, "tvd": tvd, "tvd_unit": unit_at(pos["tvd"]), "well_id": well_id(rel), "source_rel_path": rel})
        if out:
            found = True
            ctx.sink.add("HFTS2.SURVEY_STATION", out)
    if not found:
        ctx.issue("survey_header_not_found", rel, "", "No sheet had a recognizable MD, inclination and azimuth header.", severity="error")
        ctx.failed.append(rel)


def run_frac_map(task, ctx):
    for rel in task["files"]:
        for sheet, rows in _sheets(ctx.src(rel)):
            head = [clean(str(h)) if h is not None else None for h in rows[0]]
            p = {h: i for i, h in enumerate(head) if h}
            known = {"TopPerf", "BottomPerf", "Stage Start (UTC)", "Well", "Stage", "Frac 1", "Frac 2", "Frac 3", "Cluster #", "Perf #"}
            if not known <= set(p):
                ctx.issue("frac_map_layout", rel, sheet, f"Missing columns: {sorted(known - set(p))}", severity="error")
                continue
            for j, r in enumerate(rows[1:], start=2):
                if r[p["Stage"]] is None:
                    continue
                ts = r[p["Stage Start (UTC)"]]
                other = {head[i]: (str(v) if isinstance(v, dt.datetime) else v) for i, v in enumerate(r) if head[i] and head[i] not in known and v is not None}
                ctx.sink.add("HFTS2.FRACTURE_MAP", [{"monitored_well": clean(str(r[p["Well"]])), "stage": int(r[p["Stage"]]), "stage_start_utc": ts if isinstance(ts, dt.datetime) else None, "top_perf": to_float(r[p["TopPerf"]]), "bottom_perf": to_float(r[p["BottomPerf"]]), "frac_1": to_float(r[p["Frac 1"]]), "frac_2": to_float(r[p["Frac 2"]]), "frac_3": to_float(r[p["Frac 3"]]), "cluster_count": None if r[p["Cluster #"]] is None else int(r[p["Cluster #"]]), "perf_count": None if r[p["Perf #"]] is None else int(r[p["Perf #"]]), "other_columns_json": json.dumps(other) if other else None, "source_row": j, "source_rel_path": rel}])


ROCK = {"DEPTH_MD_ft": "depth_md_ft", "TVD_ft": "tvd_ft", "INC_deg": "inc_deg", "ORIENT": "orient", "RHOB_gcc": "rhob_gcc", "DTC_usft": "dtc_usft", "DTS_usft": "dts_usft", "Vp_ms": "vp_ms", "Vs_ms": "vs_ms", "PR_dyn": "pr_dyn", "E_GPa": "e_gpa", "E_Mpsi": "e_mpsi", "BI_E_pct": "bi_e_pct", "BI_PR_pct": "bi_pr_pct", "BI_pct": "bi_pct"}


def run_rock_props(task, ctx):
    rel = task["files"][0]
    wid = well_id(rel)
    for batch, start in stream_strings(ctx, rel):
        n = batch.num_rows
        cols = {v: numeric(batch.column(k), ctx, rel, k, start) for k, v in ROCK.items()}
        ctx.sink.add_arrow("HFTS2.ROCK_PROPERTY", pa.table({**cols, "well_id": pa.repeat(pa.scalar(wid, pa.string()), n), "source_rel_path": pa.repeat(pa.scalar(rel), n), "source_record_no": pa.array(np.arange(start, start + n, dtype=np.int64))}))


def _fiber_wells(rel):
    m = re.search(r"Anadarko_(B\d\w*)_\((B\d\w*)\)_CWC", rel)
    return (m[1], m[2]) if m else (None, None)


def _attr(v):
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if isinstance(v, np.ndarray):
        return [_attr(x) for x in v.tolist()]
    return v


def _iso(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(dt.timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def _depth_table(ctx, rel):
    """Read the CSVH channel depth table, validating the declared size and unit."""
    with open(ctx.src(rel), encoding="latin-1", newline="") as f:
        lines = [ln.strip() for ln in f]
    start = lines.index("~DATA")
    header, units = lines[start + 1], lines[start + 2]
    if "Depth" not in header or "mKB" not in units:
        raise ValueError(f"Unexpected depth table header: {header} / {units}")
    table = {}
    for ln in lines[start + 3:]:
        if ln:
            c, d = ln.split(",")
            table[int(c)] = float(d)
    declared = next((int(re.search(r"(\d+)", ln.split(",", 1)[1])[1]) for ln in lines if ln.startswith("row_index.size")), None)
    if declared != len(table):
        raise ValueError(f"Depth table declares {declared} rows, found {len(table)}.")
    return table


def run_fiber_meta(task, ctx):
    table_rel = task["params"]["depth_table"]
    wells_with_depth = {_fiber_wells(table_rel)[0]}
    table = _depth_table(ctx, table_rel)
    ctx.sink.add("HFTS2.FIBER_CHANNEL_DEPTH", [{"fiber_well": _fiber_wells(table_rel)[0], "channel": c, "depth_m_kb": d, "source_rel_path": table_rel} for c, d in table.items()])
    for rel in task["files"]:
        fw, tw = _fiber_wells(rel)
        with h5py.File(ctx.src(rel), "r") as f:
            acq = f["Acquisition"]
            raw_g = acq["Raw[0]"]
            ds, tm = raw_g["RawData"], raw_g["RawDataTime"]
            dims = _attr(ds.attrs.get("Dimensions"))
            if list(dims or []) != ["locus", "time"]:
                ctx.issue("fiber_unexpected_dimensions", rel, "", f"Dimensions {dims}", severity="error")
            if ds.shape != (acq.attrs["NumberOfLoci"], tm.shape[0]):
                ctx.issue("fiber_shape_mismatch", rel, "", f"RawData {ds.shape}, loci {acq.attrs['NumberOfLoci']}, times {tm.shape[0]}", severity="error")
            ctx.sink.add("HFTS2.FIBER_FILE", [{"file_id": short_hash(rel), "fiber_well": fw, "treatment_well": tw, "acquisition_id": _attr(acq.attrs.get("AcquisitionId")), "measurement_start_utc": _iso(_attr(acq.attrs.get("MeasurementStartTime"))), "part_start_utc": _iso(_attr(ds.attrs.get("PartStartTime"))), "part_end_utc": _iso(_attr(ds.attrs.get("PartEndTime"))), "n_loci": int(ds.shape[0]), "n_times": int(ds.shape[1]), "gauge_length_m": float(acq.attrs["GaugeLength"]), "spatial_sampling_m": float(acq.attrs["SpatialSamplingInterval"]), "output_data_rate_hz": float(raw_g.attrs["OutputDataRate"]), "raw_data_unit": _attr(raw_g.attrs.get("RawDataUnit")), "dimensions": ",".join(dims or []), "pulse_rate_hz": float(acq.attrs["PulseRate"]), "min_frequency_hz": float(acq.attrs["MinimumFrequency"]), "max_frequency_hz": float(acq.attrs["MaximumFrequency"]), "depth_mapping_available": fw in wells_with_depth, "source_rel_path": rel}])


def run_fiber_samples(task, ctx):
    table_rel = task["params"]["depth_table"]
    depth_well = _fiber_wells(table_rel)[0]
    table = _depth_table(ctx, table_rel)
    depths = np.full(max(table) + 1, np.nan)
    for c, d in table.items():
        depths[c] = d
    for rel in task["files"]:
        fw, _tw = _fiber_wells(rel)
        fid = short_hash(rel)
        with h5py.File(ctx.src(rel), "r") as f:
            raw_g = f["Acquisition/Raw[0]"]
            unit = _attr(raw_g.attrs.get("RawDataUnit"))
            if unit != "rad/10430.4":
                ctx.issue("fiber_unit_changed", rel, "", f"RawDataUnit {unit}; samples not converted.", severity="error")
                ctx.failed.append(rel)
                continue
            ds, times = raw_g["RawData"], raw_g["RawDataTime"][()]
            n_loci, n_t = ds.shape
            ms = (times / 1000).astype("int64")
            for start in range(0, n_loci, 1000):  # read in slices so a file is never fully in memory
                stop = min(start + 1000, n_loci)
                block = ds[start:stop, :]
                loci = np.repeat(np.arange(start, stop, dtype=np.int64), n_t)
                dep = depths[loci] if fw == depth_well and stop <= depths.size else np.full(loci.size, np.nan)
                raw = block.reshape(-1).astype("int64")
                ctx.sink.add_arrow("HFTS2.FIBER_PHASE_SAMPLE", pa.table({"file_id": pa.repeat(pa.scalar(fid), loci.size), "fiber_well": pa.repeat(pa.scalar(fw, pa.string()), loci.size), "sample_time_utc": pa.array(np.tile(ms, stop - start), pa.timestamp("ms")), "locus": pa.array(loci), "raw_count": pa.array(raw), "phase_rad": pa.array(raw / 10430.4), "depth_m_kb": pa.array(dep, mask=np.isnan(dep))}))
