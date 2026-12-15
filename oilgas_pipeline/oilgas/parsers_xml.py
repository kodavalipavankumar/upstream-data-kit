"""Volve daily drilling reports and WITSML objects.

Security and privacy: XML parsers run with entity resolution and network access
disabled. WITSML commonData private fields (user names, IP addresses) are never read.
"""
from __future__ import annotations

import datetime as dt
import os
import re
from collections import defaultdict

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
from lxml import etree

from .common import clean, norm_wellbore, parse_iso_utc, short_hash, to_float
from .schemas import ANGLE_TO_DEG, CHANNELS, CORE_CHANNELS, DDR_BORE, DDR_SECTIONS, DDR_STATUS, NORM_RANGES, UNIT_FACTORS, WITSML_CHILDREN, WITSML_OBJECTS, colname

NS = "{http://www.witsml.org/schemas/1series}"
HDT = "Daily Drilling Report - HTML Version"
PDT = "Daily Drilling report - PDF Version"
XDT = "Daily Drilling Report - XML Version"


def _parser():
    return etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)


def _compile(fields):
    return [(path, kind, colname(path), "/".join(NS + p for p in path.split("/"))) for path, kind in fields]


def extract(el, compiled, ctx, rel):
    row = {}
    for path, kind, col, q in compiled:
        e = el.find(q)
        text = clean(e.text) if e is not None else None
        if kind == "str":
            row[col] = text
        elif kind == "ts":
            row[col + "_raw"] = text
            try:
                row[col + "_utc"] = parse_iso_utc(text)
            except ValueError:
                row[col + "_utc"] = None
                ctx.issue("unparsed_timestamp", rel, path, "Timestamp could not be parsed; raw text retained.", text)
        else:
            try:
                row[col] = to_float(text)
            except ValueError:
                row[col] = None
                ctx.issue("non_numeric_value", rel, path, "Non-numeric value; NULL in the numeric column.", text)
            row[col + "_uom"] = e.get("uom") if e is not None else None
            if kind == "numd":
                row[col + "_datum"] = e.get("datum") if e is not None else None
    return row


def _local(el):
    return el.tag[len(NS):] if isinstance(el.tag, str) and el.tag.startswith(NS) else el.tag


_DDR = {k: (v[0], _compile(v[2]), {p.split("/")[0] for p, _ in v[2]}) for k, v in DDR_SECTIONS.items()}
_STATUS, _BORE = _compile(DDR_STATUS), _compile(DDR_BORE)
_DDR_TOP = {"nameWell", "nameWellbore", "name", "dTimStart", "dTimEnd", "versionKind", "createDate", "wellAlias", "wellboreAlias", "wellboreInfo", "statusInfo"}
_NOT_EXTRACTED = {"nozzle"}  # bit nozzle detail is intentionally out of scope; see the validation report


def _alias(parent, tag, system):
    for a in parent.findall(NS + tag):
        if clean(a.findtext(NS + "namingSystem")) == system:
            return clean(a.findtext(NS + "name"))
    return None


def _ts(ctx, rel, text):
    try:
        return parse_iso_utc(text)
    except ValueError:
        ctx.issue("unparsed_timestamp", rel, "", "Timestamp could not be parsed; raw text retained.", text)
        return None


def run_ddr(task, ctx):
    for rel in task["files"]:
        try:
            root = etree.parse(ctx.src(rel), _parser()).getroot()
        except etree.XMLSyntaxError as e:
            ctx.issue("xml_syntax_error", rel, "", str(e), severity="error")
            ctx.failed.append(rel)
            continue
        reports = root.findall(NS + "drillReport")
        if len(reports) != 1:
            ctx.issue("ddr_report_count", rel, "", f"Expected one drillReport, found {len(reports)}.", severity="error")
            if not reports:
                ctx.failed.append(rel)
                continue
        r = reports[0]
        stem = os.path.splitext(os.path.basename(rel))[0]
        name_bore = clean(r.findtext(NS + "nameWellbore"))
        npd_code = _alias(r, "wellboreAlias", "NPD code")
        norm = norm_wellbore(npd_code or name_bore)
        m = re.search(r"_(\d{4})_(\d{2})_(\d{2})$", stem)
        def twin(folder, ext):
            return rel.replace(XDT, folder)[: -4] + ext

        status, bore = r.find(NS + "statusInfo"), r.find(NS + "wellboreInfo")
        row = {"report_id": stem, "name_well": clean(r.findtext(NS + "nameWell")), "name_wellbore": name_bore, "wellbore_norm": norm, "npd_wellbore_code_alias": npd_code, "npd_wellbore_number_alias": _alias(r, "wellboreAlias", "NPD number"), "report_period_start_raw": clean(r.findtext(NS + "dTimStart")), "report_period_end_raw": clean(r.findtext(NS + "dTimEnd")), "report_date": dt.date(int(m[1]), int(m[2]), int(m[3])) if m else None, "version_kind": clean(r.findtext(NS + "versionKind")), "create_date_raw": clean(r.findtext(NS + "createDate")), "xml_rel_path": rel}
        row["report_period_start_utc"], row["report_period_end_utc"] = _ts(ctx, rel, row["report_period_start_raw"]), _ts(ctx, rel, row["report_period_end_raw"])
        for folder, ext, col in ((HDT, ".html", "html_rel_path"), (PDT, ".pdf", "pdf_rel_path")):
            t = twin(folder, ext)
            if os.path.exists(ctx.src(t)):
                row[col] = t
            else:
                ctx.issue("ddr_twin_missing", rel, col, f"No {ext} twin for this report.")
        if status is not None:
            row.update(extract(status, _STATUS, ctx, rel))
        if bore is not None:
            row.update(extract(bore, _BORE, ctx, rel))
            row["rig_name_npd"], row["rig_code_npd"] = _alias(bore, "rigAlias", "NPD Name"), _alias(bore, "rigAlias", "NPD code")
        ctx.sink.add("VOLVE.DDR_REPORT", [row])
        seq = defaultdict(int)
        for child in r:
            if not isinstance(child.tag, str):
                continue
            tag = _local(child)
            if tag in _DDR:
                table, compiled, known = _DDR[tag]
                seq[tag] += 1
                rec = extract(child, compiled, ctx, rel)
                rec.update(report_id=stem, seq=seq[tag], wellbore_norm=norm, source_rel_path=rel)
                ctx.sink.add(f"VOLVE.{table}", [rec])
                for sub in child:
                    if isinstance(sub.tag, str) and _local(sub) not in known | _NOT_EXTRACTED:
                        ctx.issue("ddr_unmapped_field", rel, f"{tag}/{_local(sub)}", "Element present in the source but not mapped.")
            elif tag not in _DDR_TOP:
                ctx.issue("ddr_unmapped_section", rel, tag, "Section present in the source but not mapped.")


_OBJ = {k: (v[0], _compile(v[2])) for k, v in WITSML_OBJECTS.items()}
_CHILD_BY_PARENT = defaultdict(list)
for _el, (_p, _name, _g, _f) in WITSML_CHILDREN.items():
    _CHILD_BY_PARENT[_p].append((_el, _name, _compile(_f)))


def _read_meta(path):
    """Parse a MetaFileInfo.txt mapping numbered folders to wellbore names and uids."""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.match(r"^(\d+)\s+(.*?)\s*\(([^()]*)\)\(", line.strip())
            if m:
                out[m[1]] = m[3]
    return out


def run_witsml_meta(task, ctx):
    metas = {}
    for rel in task["files"]:
        parts = rel.replace("\\", "/").split("/")
        wit_at = next(i for i, p in enumerate(parts) if p == "WITSML Realtime drilling data")
        folder = parts[wit_at + 1]
        try:
            root = etree.parse(ctx.src(rel), _parser()).getroot()
        except etree.XMLSyntaxError as e:
            ctx.issue("xml_syntax_error", rel, "", str(e), severity="error")
            ctx.failed.append(rel)
            continue
        for obj in root:
            if not isinstance(obj.tag, str):
                continue
            tag = _local(obj)
            if tag == "well":
                loc = obj.find(NS + "wellLocation")
                wd = obj.find(NS + "waterDepth")
                spud = clean(obj.findtext(NS + "dTimSpud"))
                ctx.sink.add("VOLVE.WITSML_WELL", [{"uid": obj.get("uid"), "name": clean(obj.findtext(NS + "name")), "field": clean(obj.findtext(NS + "field")), "country": clean(obj.findtext(NS + "country")), "block": clean(obj.findtext(NS + "block")), "time_zone": clean(obj.findtext(NS + "timeZone")), "operator": clean(obj.findtext(NS + "operator")), "purpose_well": clean(obj.findtext(NS + "purposeWell")), "dtim_spud_raw": spud, "dtim_spud_utc": _ts(ctx, rel, spud), "water_depth": to_float(wd.text) if wd is not None else None, "water_depth_uom": wd.get("uom") if wd is not None else None, "latitude": to_float(loc.findtext(NS + "latitude")) if loc is not None else None, "longitude": to_float(loc.findtext(NS + "longitude")) if loc is not None else None, "location_crs": clean(loc.findtext(NS + "wellCRS")) if loc is not None else None, "folder_name": folder, "source_rel_path": rel}])
            elif tag == "wellbore":
                d = parts[wit_at + 2]
                meta_key = "/".join(parts[: wit_at + 2])
                if meta_key not in metas:
                    metas[meta_key] = _read_meta(ctx.src(meta_key + "/MetaFileInfo.txt"))
                expected = metas[meta_key].get(d)
                kick = clean(obj.findtext(NS + "dTimKickoff"))
                name = clean(obj.findtext(NS + "name"))
                matches = None if expected is None else expected == obj.get("uid")
                if matches is False:
                    ctx.issue("witsml_meta_uid_mismatch", rel, d, f"MetaFileInfo lists {expected}, file has {obj.get('uid')}.")
                ctx.sink.add("VOLVE.WITSML_WELLBORE", [{"uid_well": obj.get("uidWell"), "uid": obj.get("uid"), "name_well": clean(obj.findtext(NS + "nameWell")), "name": name, "wellbore_norm": norm_wellbore(name), "parent_wellbore": clean(obj.findtext(NS + "parentWellbore")), "status_wellbore": clean(obj.findtext(NS + "statusWellbore")), "purpose_wellbore": clean(obj.findtext(NS + "purposeWellbore")), "type_wellbore": clean(obj.findtext(NS + "typeWellbore")), "shape": clean(obj.findtext(NS + "shape")), "dtim_kickoff_raw": kick, "dtim_kickoff_utc": _ts(ctx, rel, kick), "folder_name": folder, "wellbore_dir": d, "meta_uid_matches": matches, "source_rel_path": rel}])
            elif tag in _OBJ:
                table, compiled = _OBJ[tag]
                key = {"uid_well": obj.get("uidWell"), "uid_wellbore": obj.get("uidWellbore"), "uid": obj.get("uid"), "name_well": clean(obj.findtext(NS + "nameWell")), "name_wellbore": clean(obj.findtext(NS + "nameWellbore"))}
                key["wellbore_norm"] = norm_wellbore(key["name_wellbore"])
                ctx.sink.add(f"VOLVE.{table}", [{**extract(obj, compiled, ctx, rel), **key, "source_rel_path": rel}])
                for el, name, comp in _CHILD_BY_PARENT.get(tag, []):
                    rows = [{**extract(c, comp, ctx, rel), **key, "uid": c.get("uid"), "parent_uid": obj.get("uid"), "source_rel_path": rel} for c in obj.findall(NS + el)]
                    if el == "trajectoryStation":
                        for r in rows:
                            for a in ("incl", "azi"):
                                f = ANGLE_TO_DEG.get(r[a + "_uom"])
                                r[a + "_deg"] = None if r[a] is None or f is None else r[a] * f
                    if rows:
                        ctx.sink.add(f"VOLVE.{name}", rows)
            else:
                ctx.issue("witsml_unmapped_object", rel, tag, "WITSML object type has no mapping.", severity="error")


def _parse_log_xml(path):
    meta, curves, mnem, units, lines, attrs, n_logs = {}, [], None, None, [], {}, 0
    for _ev, el in etree.iterparse(path, events=("end",), huge_tree=True, resolve_entities=False, no_network=True):
        if not isinstance(el.tag, str):
            continue
        tag = _local(el)
        if tag == "data":
            lines.append(el.text or "")
            el.clear()
            parent = el.getparent()
            while el.getprevious() is not None:
                del parent[0]
        elif tag == "logCurveInfo":
            curves.append({k: clean(el.findtext(NS + k)) for k in ("mnemonic", "unit", "classWitsml", "curveDescription", "typeLogData", "nullValue")})
        elif tag == "mnemonicList":
            mnem = (el.text or "").split(",")
        elif tag == "unitList":
            units = (el.text or "").split(",")
        elif tag == "log":
            n_logs += 1
            attrs = dict(el.attrib)
        else:
            parent = el.getparent()
            if parent is not None and parent.tag == NS + "log" and tag not in meta:
                meta[tag] = clean(el.text)
    return meta, curves, mnem, units, lines, attrs, n_logs


def _as_float_or_none(s):
    try:
        return None if s is None else float(s)
    except ValueError:
        return None


def _read_columns(ctx, rel, lines, n_cols, idx_pos, rejected):
    names = [f"c{i}" for i in range(n_cols)]

    def on_invalid(row):
        rejected.append(1)
        ctx.issue("witsml_row_wrong_field_count", rel, f"data line ~{row.number}", f"expected {row.expected_columns}, found {row.actual_columns}", row.text, "error")
        return "skip"

    buf = pa.py_buffer("\n".join(lines).encode("utf-8"))
    read_opts = pacsv.ReadOptions(column_names=names, use_threads=False, block_size=max(1 << 20, buf.size + 1))
    parse_opts = pacsv.ParseOptions(delimiter=",", quote_char=False, invalid_row_handler=on_invalid)
    nulls = ["", "NaN", "nan", "NULL", "null", "None"]
    numeric_types = {n: (pa.string() if i == idx_pos else pa.float64()) for i, n in enumerate(names)}
    try:
        return pacsv.read_csv(pa.BufferReader(buf), read_options=read_opts, parse_options=parse_opts, convert_options=pacsv.ConvertOptions(column_types=numeric_types, null_values=nulls, strings_can_be_null=True))
    except pa.ArrowInvalid:
        rejected.clear()
        t = pacsv.read_csv(pa.BufferReader(buf), read_options=read_opts, parse_options=parse_opts, convert_options=pacsv.ConvertOptions(column_types={n: pa.string() for n in names}, null_values=nulls, strings_can_be_null=True))
        arrays = []
        for i, n in enumerate(names):
            col = t.column(n)
            if i != idx_pos:
                try:
                    col = col.cast(pa.float64())
                except pa.ArrowInvalid:
                    pass
            arrays.append(col)
        return pa.table(arrays, names=names)


def _select_channels(value_mnems, unit_of):
    chosen = {}
    for channel, (target, prefs) in CHANNELS.items():
        m = next((p for p in prefs if p in value_mnems), None)
        if m is None:
            continue
        unit = unit_of.get(m)
        factor, status = UNIT_FACTORS.get((unit, target), (None, "unresolved"))
        chosen[channel] = {"mnemonic": m, "unit": unit, "target": target, "factor": factor, "status": status}
    return chosen


def _process_log(rel, ctx, write_long):
    meta, curves, mnem, units, lines, attrs, n_logs = _parse_log_xml(ctx.src(rel))
    if n_logs != 1:
        ctx.issue("witsml_log_count", rel, "", f"Expected one log object, found {n_logs}.", severity="error")
    uw, ub, ul = attrs.get("uidWell"), attrs.get("uidWellbore"), attrs.get("uid")
    log_key, part_id = f"{uw}|{ub}|{ul}", short_hash(rel)
    index_type = meta.get("indexType")
    if not mnem:
        if lines:
            ctx.issue("witsml_no_mnemonics", rel, "", "File has data rows but no mnemonicList; values could not be aligned.", severity="error")
            ctx.failed.append(rel)
            return
        ctx.issue("witsml_header_only_log", rel, "", "Log object has curve definitions but no data section; there are no values to convert.", severity="info")
        ctx.sink.add("VOLVE.WITSML_LOG_CURVE", [{"log_key": log_key, "part_id": part_id, "mnemonic": c["mnemonic"], "position": i, "unit_curve_info": c["unit"], "class_witsml": c["classWitsml"], "curve_description": c["curveDescription"], "type_log_data": c["typeLogData"], "null_value_declared": c["nullValue"] or meta.get("nullValue"), "n_values": 0, "n_text_values": 0, "n_undeclared_sentinel": 0} for i, c in enumerate(curves)])
        ctx.sink.add("VOLVE.WITSML_LOG_PART", [{"log_key": log_key, "part_id": part_id, "uid_well": uw, "uid_wellbore": ub, "uid_log": ul, "name_well": meta.get("nameWell"), "name_wellbore": meta.get("nameWellbore"), "wellbore_norm": norm_wellbore(meta.get("nameWellbore")), "log_name": meta.get("name"), "service_company": meta.get("serviceCompany"), "index_kind": {"date time": "time", "measured depth": "depth"}.get(index_type), "index_type": index_type, "index_curve": meta.get("indexCurve"), "direction": meta.get("direction"), "null_value_declared": meta.get("nullValue"), "creation_date_raw": meta.get("creationDate"), "n_rows": 0, "n_rows_rejected": 0, "n_mnemonics": len(curves), "n_index_out_of_order": 0, "non_utc_offset_values": 0, "is_drilling_log": False, "file_bytes": os.path.getsize(ctx.src(rel)), "source_rel_path": rel}])
        return
    index_kind = {"date time": "time", "measured depth": "depth"}.get(index_type)
    if index_kind is None:
        ctx.issue("witsml_unknown_index_type", rel, "", f"Unsupported indexType {index_type!r}; values not read.", severity="error")
        ctx.failed.append(rel)
        return
    if len(set(mnem)) != len(mnem):
        ctx.issue("witsml_duplicate_mnemonic", rel, "", "mnemonicList repeats a mnemonic; the later column is excluded.", severity="warning")
    units = units if units is not None else []
    if len(units) != len(mnem):
        ctx.issue("witsml_unit_list_length", rel, "", f"{len(units)} units for {len(mnem)} mnemonics; unit list is not used.", severity="error")
        units = [None] * len(mnem)
    icurve = (meta.get("indexCurve") or mnem[0]).lower()
    idx_pos = next((i for i, m in enumerate(mnem) if m.lower() == icurve), None)
    if idx_pos is None:
        ctx.issue("witsml_index_curve_missing", rel, "", f"indexCurve {meta.get('indexCurve')!r} is not in mnemonicList; first column used.", severity="error")
        idx_pos = 0
    by_info = {c["mnemonic"]: c for c in curves}
    for m in by_info:
        if m not in mnem:
            ctx.issue("witsml_curve_not_in_list", rel, m, "logCurveInfo mnemonic is absent from mnemonicList.")
    rejected: list[int] = []
    tbl = _read_columns(ctx, rel, lines, len(mnem), idx_pos, rejected) if lines else None
    n = tbl.num_rows if tbl is not None else 0
    index_raw = tbl.column(f"c{idx_pos}").combine_chunks() if n else None
    out_of_order = non_utc = 0
    idx_np, valid = None, None
    t_first = t_last = d_first = d_last = None
    if n:
        if index_kind == "time":
            non_utc = int(n - (pc.sum(pc.ends_with(index_raw, "Z")).as_py() or 0))
            try:
                ts = index_raw.cast(pa.timestamp("ms", tz="UTC")).cast(pa.timestamp("ms"))
            except pa.ArrowInvalid:
                parsed = []
                for v in index_raw.to_pylist():
                    try:
                        parsed.append(parse_iso_utc(v))
                    except ValueError:
                        parsed.append(None)
                ts = pa.array(parsed, pa.timestamp("ms"))
            valid = ~np.asarray(ts.is_null().to_numpy(zero_copy_only=False))
            idx_np = ts.to_numpy(zero_copy_only=False).astype("datetime64[ms]").astype("int64")
            if not valid.all():
                ctx.issue("witsml_bad_time_index", rel, "", f"{int((~valid).sum())} rows have unreadable or offset-free timestamps and are excluded.", severity="error")
            if non_utc:
                ctx.issue("witsml_non_utc_offset", rel, "", f"{non_utc} index values do not end in Z; converted using their stated offsets where present.")
        else:
            try:
                dep = index_raw.cast(pa.float64())
            except pa.ArrowInvalid:
                dep = pa.array([_as_float_or_none(v) for v in index_raw.to_pylist()], pa.float64())
            idx_np = dep.to_numpy(zero_copy_only=False).astype(float)
            valid = ~np.isnan(idx_np)
            if not valid.all():
                ctx.issue("witsml_bad_depth_index", rel, "", f"{int((~valid).sum())} rows have unreadable depth and are excluded.", severity="error")
        if valid.any():
            ordered = idx_np[valid]
            steps = np.diff(ordered)
            out_of_order = int((steps > 0).sum() if meta.get("direction") == "decreasing" else (steps < 0).sum())
            if index_kind == "time":
                t_first = dt.datetime(1970, 1, 1) + dt.timedelta(milliseconds=int(ordered[0]))
                t_last = dt.datetime(1970, 1, 1) + dt.timedelta(milliseconds=int(ordered[-1]))
            else:
                d_first, d_last = float(ordered[0]), float(ordered[-1])
    seen, value_columns, unit_of, curve_rows = set(), {}, {}, []
    for i, m in enumerate(mnem):
        info = by_info.get(m, {})
        ul_u, ci_u = units[i] or None, info.get("unit")
        row = {"log_key": log_key, "part_id": part_id, "mnemonic": m, "position": i, "unit_list_value": ul_u, "unit_curve_info": ci_u, "units_agree": (ul_u or "") == (ci_u or ""), "class_witsml": info.get("classWitsml"), "curve_description": info.get("curveDescription"), "type_log_data": info.get("typeLogData"), "n_values": 0, "n_text_values": 0, "n_undeclared_sentinel": 0}
        if i != idx_pos and ul_u != ci_u and ci_u is not None and ul_u is not None:
            ctx.issue("witsml_unit_disagreement", rel, m, f"unitList says {ul_u}, logCurveInfo says {ci_u}. unitList is used.")
        curve_rows.append(row)
        if i == idx_pos or m in seen:
            continue
        seen.add(m)
        unit_of[m] = ul_u or ci_u
        decl = info.get("nullValue") if info.get("nullValue") is not None else meta.get("nullValue")
        row["null_value_declared"] = decl
        if not n:
            continue
        col = tbl.column(f"c{i}").combine_chunks()
        if pa.types.is_floating(col.type):
            v = col.to_numpy(zero_copy_only=False).astype(float)
            mask = ~np.isnan(v) & valid
            nv = _as_float_or_none(decl)
            if nv is not None:
                mask &= v != nv
            else:
                row["n_undeclared_sentinel"] = int((v == -999.25).sum())
            cnt = int(mask.sum())
            row["n_values"] = cnt
            if cnt:
                row["value_min"], row["value_max"] = float(v[mask].min()), float(v[mask].max())
            value_columns[m] = (v, mask, None)
        else:
            texts = col.to_pylist()
            mask = np.fromiter((t is not None and t != decl for t in texts), bool, len(texts)) & valid
            row["n_values"] = row["n_text_values"] = int(mask.sum())
            value_columns[m] = (None, mask, texts)
    channels = _select_channels(set(value_columns), unit_of)
    is_drilling = len(CORE_CHANNELS & set(channels)) >= 2
    for row in curve_rows:
        for ch, c in channels.items():
            if row["mnemonic"] == c["mnemonic"]:
                row["canonical_channel"] = ch
    ctx.sink.add("VOLVE.WITSML_LOG_CURVE", curve_rows)
    name_b = meta.get("nameWellbore")
    norm = norm_wellbore(name_b)
    iu = unit_of.get(mnem[idx_pos]) or units[idx_pos] or by_info.get(mnem[idx_pos], {}).get("unit") if index_kind == "depth" else None
    ctx.sink.add("VOLVE.WITSML_LOG_PART", [{"log_key": log_key, "part_id": part_id, "uid_well": uw, "uid_wellbore": ub, "uid_log": ul, "name_well": meta.get("nameWell"), "name_wellbore": name_b, "wellbore_norm": norm, "log_name": meta.get("name"), "service_company": meta.get("serviceCompany"), "index_kind": index_kind, "index_type": index_type, "index_curve": meta.get("indexCurve"), "direction": meta.get("direction"), "null_value_declared": meta.get("nullValue"), "creation_date_raw": meta.get("creationDate"), "index_first_raw": index_raw[0].as_py() if n else None, "index_last_raw": index_raw[-1].as_py() if n else None, "index_time_first_utc": t_first, "index_time_last_utc": t_last, "index_depth_first": d_first, "index_depth_last": d_last, "index_uom": iu, "n_rows": n, "n_rows_rejected": len(rejected) + (int((~valid).sum()) if n else 0), "n_mnemonics": len(mnem), "n_index_out_of_order": out_of_order, "non_utc_offset_values": non_utc, "is_drilling_log": is_drilling, "file_bytes": os.path.getsize(ctx.src(rel)), "source_rel_path": rel}])
    for ch, c in channels.items():
        v, mask, _texts = value_columns[c["mnemonic"]]
        c["in_range"], c["n_out"] = None, None
        if v is not None and c["factor"] is not None and n:
            lo, hi = NORM_RANGES[ch]
            conv = v * c["factor"]
            c["in_range"] = (conv >= lo) & (conv <= hi)  # NaN compares False, and NaN rows are already outside mask
            c["n_out"] = int((mask & ~c["in_range"]).sum())
            if c["n_out"]:
                ctx.issue("witsml_norm_out_of_range", rel, c["mnemonic"], f"{c['n_out']} {ch} values fall outside {lo} to {hi} {c['target']} after conversion; the normalized value is NULL and the raw value is kept.")
    if channels:
        ctx.sink.add("VOLVE.WITSML_LOG_CHANNEL_MAP", [{"log_key": log_key, "part_id": part_id, "canonical_channel": ch, "source_mnemonic": c["mnemonic"], "source_unit": c["unit"], "normalized_unit": c["target"], "conversion_factor": c["factor"], "unit_status": c["status"], "n_norm_out_of_range": c["n_out"]} for ch, c in channels.items()])
        for ch, c in channels.items():
            if c["status"] == "unresolved":
                ctx.issue("witsml_channel_unit_unresolved", rel, c["mnemonic"], f"Unit {c['unit']!r} cannot be normalized for {ch}; raw values kept and the normalized column is NULL.")
    if not n or not valid.any():
        return
    kept = np.flatnonzero(valid)
    if index_kind == "time":
        index_arrow = pa.array(idx_np[kept], pa.timestamp("ms"))
    else:
        index_arrow = pa.array(idx_np[kept], pa.float64())
    if is_drilling:
        cols = {"log_key": pa.repeat(pa.scalar(log_key), len(kept)), "part_id": pa.repeat(pa.scalar(part_id), len(kept)), "uid_wellbore": pa.repeat(pa.scalar(ub, pa.string()), len(kept)), "wellbore_norm": pa.repeat(pa.scalar(norm, pa.string()), len(kept)), "log_name": pa.repeat(pa.scalar(meta.get("name"), pa.string()), len(kept)), "service_company": pa.repeat(pa.scalar(meta.get("serviceCompany"), pa.string()), len(kept))}
        if index_kind == "time":
            cols["index_time_utc"] = index_arrow
        else:
            cols["index_depth"] = index_arrow
            cols["index_uom"] = pa.repeat(pa.scalar(iu, pa.string()), len(kept))
        for ch, c in channels.items():
            v, mask, _texts = value_columns[c["mnemonic"]]
            if v is None:
                continue
            raw = v[kept]
            good = mask[kept]
            cols[f"{ch}_raw"] = pa.array(raw, pa.float64(), mask=~good)
            cols[f"{ch}_raw_unit"] = pa.repeat(pa.scalar(c["unit"], pa.string()), len(kept))
            if c["factor"] is not None:
                cols[f"{ch}_norm"] = pa.array(raw * c["factor"], pa.float64(), mask=~(good & c["in_range"][kept]))
        ctx.sink.add_arrow("VOLVE.WITSML_DRILLING_TIME" if index_kind == "time" else "VOLVE.WITSML_DRILLING_DEPTH", pa.table(cols))
    if write_long:
        names = list(value_columns)
        idx_parts, val_parts, code_parts, text_rows = [], [], [], []
        for code, m in enumerate(names):
            v, mask, texts = value_columns[m]
            if v is not None:
                sel = np.flatnonzero(mask)
                idx_parts.append(idx_np[sel])
                val_parts.append(v[sel])
                code_parts.append(np.full(sel.size, code, dtype=np.int32))
            else:
                text_rows += [(int(idx_np[i]) if index_kind == "time" else float(idx_np[i]), m, texts[i]) for i in np.flatnonzero(mask)]
        table = "VOLVE.WITSML_CURVE_VALUE_TIME" if index_kind == "time" else "VOLVE.WITSML_CURVE_VALUE_DEPTH"
        icol = "index_time_utc" if index_kind == "time" else "index_depth"
        ityp = pa.timestamp("ms") if index_kind == "time" else pa.float64()
        if idx_parts:
            all_idx, all_val, all_code = np.concatenate(idx_parts), np.concatenate(val_parts), np.concatenate(code_parts)
            if all_idx.size:
                ctx.sink.add_arrow(table, pa.table({"log_key": pa.repeat(pa.scalar(log_key), all_idx.size), "part_id": pa.repeat(pa.scalar(part_id), all_idx.size), icol: pa.array(all_idx, ityp), "mnemonic": pa.DictionaryArray.from_arrays(pa.array(all_code), pa.array(names, pa.string())).cast(pa.string()), "value": pa.array(all_val, pa.float64())}))
        if text_rows:
            ctx.sink.add_arrow(table, pa.table({"log_key": pa.repeat(pa.scalar(log_key), len(text_rows)), "part_id": pa.repeat(pa.scalar(part_id), len(text_rows)), icol: pa.array([t[0] for t in text_rows], ityp), "mnemonic": pa.array([t[1] for t in text_rows], pa.string()), "value_text": pa.array([t[2] for t in text_rows], pa.string())}))


def run_witsml_logs(task, ctx):
    write_long = ctx.cfg["run"].get("witsml_long", True)
    for rel in task["files"]:
        try:
            _process_log(rel, ctx, write_long)
        except (etree.XMLSyntaxError, pa.ArrowInvalid, ValueError, OSError) as e:
            ctx.issue("witsml_log_unparsed", rel, "", f"{type(e).__name__}: {e}", severity="error")
            ctx.failed.append(rel)
