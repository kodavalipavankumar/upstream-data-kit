"""Discover every source file, fingerprint it, classify it and build resumable tasks."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from .common import file_sha256, long_path
from .schemas import PARSER_VERSIONS

SCOPE_ORDER = ["fracfocus", "volve_production", "ddr", "witsml_meta", "witsml_logs", "rig_telemetry", "rig_compare", "nlog", "nlog_compare", "las", "hfts_survey", "frac_map", "rock_props", "documents", "attribution", "fiber_meta", "fiber_samples"]
CORE = {"fracfocus", "volve_production", "ddr", "witsml_meta", "witsml_logs", "rig_telemetry", "attribution"}
WITSML_ROOT = "Volve/Volve_WITSML_Drilling/WITSML Realtime drilling data/"
TECH = "Volve/Volve_Well_technical_data/Well_technical_data/"
DEPTH_TABLE = "HFTS2_FieldData/inputs/field_data/fiber/Anadarko_B1H_(B3H)_CWC/ChannelDepths/All_DAS_fibre_depth_table.csvh"
F27_PLOTS = "RigData/2023_08_27/Plots/Code for plots/UT_WR 313 H002_Time Data_08272023.xlsx"
F27_DATA = "RigData/2023_08_27/Data/UT_WR 313 H002_Time Data_08272023.xlsx"


def scan(source_root: str) -> list[dict]:
    """Walk with extended-length paths; some Volve paths exceed the 260-character limit."""
    out, stack, root = [], [long_path(source_root)], long_path(source_root)
    while stack:
        with os.scandir(stack.pop()) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    st = e.stat()
                    if stat.S_ISREG(st.st_mode):
                        out.append({"rel_path": os.path.relpath(e.path, root).replace("\\", "/"), "size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns})
    out.sort(key=lambda r: r["rel_path"])
    return out


def fingerprint(files: list[dict], known: dict, source_root: str, workers: int, progress=None):
    """Fill in sha256, reusing hashes for files whose size and mtime are unchanged."""
    todo = []
    for f in files:
        k = known.get(f["rel_path"])
        if k and k["size_bytes"] == f["size_bytes"] and k["mtime_ns"] == f["mtime_ns"] and k["sha256"]:
            f["sha256"] = k["sha256"]
        else:
            todo.append(f)

    def work(f):
        f["sha256"] = file_sha256(os.path.join(source_root, f["rel_path"]))

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, _ in enumerate(ex.map(work, todo), 1):
            if progress and i % 2000 == 0:
                progress(f"hashed {i}/{len(todo)} files")
    return len(todo)


def classify(rel: str) -> tuple[str, str | None, str | None]:
    """Return (classification, parser, reason) for one path."""
    ext = os.path.splitext(rel)[1].lower()
    name = os.path.basename(rel)
    if ext in (".zip", ".tar") and "/" not in rel:
        return "excluded", None, "Original download archive, retained; its extracted contents are processed."
    if rel in ("DailyOperations.pdf", "WellOperations.pdf"):
        return "document", "documents", None
    if rel.startswith("FracFocusCSV/"):
        return ("parsed", "fracfocus", None) if ext == ".csv" else ("document", "documents", None)
    if rel.startswith("NLOG/"):
        if ext == ".csv":
            return "parsed", "nlog", None
        if ext == ".txt":
            return "near_duplicate", "nlog_compare", "Same size as the CSV but values differ; compared field by field and not loaded."
        return "document", "documents", None
    if rel.startswith("Volve/"):
        if ext == ".zip" and rel.count("/") == 1:
            return "excluded", None, "Original Volve archive, retained; its extracted contents are processed."
        if rel.startswith("Volve/Volve_Production_data/"):
            return ("parsed", "volve_production", None) if ext == ".xlsx" else ("document", "documents", None)
        if rel.startswith("Volve/Volve_Reports/"):
            return "document", "documents", None
        if rel.startswith(WITSML_ROOT):
            if name == "ServerInfo.xml":
                return "excluded", None, "Contains connection details for a former internal server; no analytical value and deliberately not loaded."
            parts = rel[len(WITSML_ROOT):].split("/")
            if ext == ".txt":
                return "supporting", None, "Folder index; used to validate WITSML folder and uid mapping."
            if ext == ".xml":
                return ("parsed", "witsml_logs", None) if len(parts) > 2 and parts[2] == "log" else ("parsed", "witsml_meta", None)
            return "unsupported", None, "Unexpected file type in WITSML tree."
        if rel.startswith(TECH):
            sub = rel[len(TECH):].split("/")[0]
            if sub == "Daily Drilling Report - XML Version":
                return "parsed", "ddr", None
            if sub in ("Daily Drilling Report - HTML Version", "Daily Drilling report - PDF Version") or ext == ".pdf":
                return "document", "documents", None
            if name == "left_intentionally_empty.txt":
                return "excluded", None, "Publisher placeholder with no data."
            if ext == ".txt":
                return "document", "documents", None
            return "unsupported", None, f"Proprietary engineering application file ({sub}); recorded but not parsed."
    if rel.startswith("RigData/"):
        if ext == ".xlsx" and re.search(r"/Data/[^/]*Time Data", rel):
            return "parsed", "rig_telemetry", None
        if ext == ".xlsx" and "/Plots/" in rel:
            return "near_duplicate", "rig_compare", "Copy under Plots; compared cell by cell with the Data workbook."
        if ext == ".txt" and re.search(r"/Data/[^/]*Time Data", rel):
            return "near_duplicate", "rig_compare", "TXT export of the same day; compared cell by cell with the Data workbook."
        if ext == ".zip":
            return "excluded", None, "Compressed companion of that day's Time Data file; not separately processed."
        if ext == ".pdf" or name == "README.txt":
            return "document", "documents", None
        if ext in (".xlsx", ".xlsm"):
            return "document", "documents", "Supporting workbook; rendered as text and not treated as telemetry."
        if ext == ".msg":
            return "unsupported", None, "Outlook message; recorded but not parsed."
        if ext in (".ipynb", ".png"):
            return "excluded", None, "Notebook or plot output; not source data."
    if rel.startswith("HFTS2_FieldData/"):
        if ext == ".las":
            return "parsed", "las", None
        if ext == ".h5":
            return "parsed", "fiber_samples", None
        if ext == ".csvh":
            return "parsed", "fiber_meta", None
        if "fracture_maps/" in rel and ext == ".xlsx":
            return "parsed", "frac_map", None
        if name.endswith("_rock_props_brittleness.csv"):
            return "parsed", "rock_props", None
        if ext in (".xlsx", ".xlsm", ".xls"):
            return "parsed", "hfts_survey", None
        if ext in (".pdf", ".txt"):
            return "document", "documents", None
        if name == "Fibres.xml":
            return "supporting", None, "Fiber configuration XML; has no channel-to-depth table and is not parsed."
        if ext == ".png":
            return "excluded", None, "Plot image; not source data."
    return "unsupported", None, "No rule covers this file; review it."


DOC_KIND = {".pdf": "pdf", ".html": "html", ".txt": "text", ".xlsx": "workbook", ".xlsm": "workbook"}


def _batches(items, size_of, limit):
    out, cur, used = [], [], 0
    for it in items:
        s = size_of(it)
        if cur and used + s > limit:
            out.append(cur)
            cur, used = [], 0
        cur.append(it)
        used += s
    if cur:
        out.append(cur)
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")[:60] + "_" + hashlib.sha256(text.encode()).hexdigest()[:8]


def build_tasks(files: list[dict], cfg: dict) -> tuple[list[dict], list[dict]]:
    """Classify files, mark HFTS byte-identical duplicates and group the rest into tasks."""
    by_parser = defaultdict(list)
    canonical: dict[str, str] = {}
    for f in files:
        cls, parser, reason = classify(f["rel_path"])
        f.update(classification=cls, parser=parser, reason=reason, duplicate_of=None, task_id=None)
    # HFTS-2 repeats some files under well_data and well_logs. Content hash decides, per the same file name.
    for f in sorted(files, key=lambda r: ("well_logs" in r["rel_path"], r["rel_path"])):
        if f["rel_path"].startswith("HFTS2_FieldData/") and f["parser"]:
            key = (f["sha256"], os.path.basename(f["rel_path"]))
            if key in canonical:
                f.update(classification="duplicate", parser=None, reason="Byte-identical to duplicate_of (same name and SHA-256).", duplicate_of=canonical[key])
            else:
                canonical[key] = f["rel_path"]
    for f in files:
        if f["parser"]:
            by_parser[f["parser"]].append(f)
    tasks: list[dict] = []
    def add(parser, slug, members, params=None):
        return tasks.append({"task_id": f"{parser}__{slug}", "parser": parser, "files": [m["rel_path"] for m in members], "params": params or {}, "members": members})

    for f in by_parser["fracfocus"]:
        add("fracfocus", _slug(os.path.basename(f["rel_path"])), [f])
    for f in by_parser["volve_production"]:
        add("volve_production", "all", [f])
    for i, b in enumerate(_batches(by_parser["ddr"], lambda f: 1, 200)):
        add("ddr", f"batch_{i:03d}", b)
    meta_by_well, logs_by_bore = defaultdict(list), defaultdict(list)
    for f in by_parser["witsml_meta"]:
        meta_by_well[f["rel_path"][len(WITSML_ROOT):].split("/")[0]].append(f)
    for f in by_parser["witsml_logs"]:
        parts = f["rel_path"][len(WITSML_ROOT):].split("/")
        logs_by_bore["/".join(parts[:2] + parts[3:4])].append(f)
    for well, members in sorted(meta_by_well.items()):
        add("witsml_meta", _slug(well), members)
    limit = cfg["run"].get("witsml_batch_mb", 400) * 1024 * 1024
    for bore, members in sorted(logs_by_bore.items()):
        for i, b in enumerate(_batches(members, lambda f: f["size_bytes"], limit)):
            add("witsml_logs", f"{_slug(bore)}_{i:03d}", b)
    by_path = {f["rel_path"]: f for f in files}
    data_for_day: dict[str, list] = defaultdict(list)
    for f in by_parser["rig_telemetry"]:
        data_for_day[f["rel_path"].split("/")[1]].append(f)
        if f["rel_path"] == F27_DATA:
            f.update(classification="unsupported", parser=None, reason=f"Truncated in the publisher's ZIP (no ZIP central directory; CRC matches). Replaced by {F27_PLOTS}.")
            continue
        add("rig_telemetry", _slug(f["rel_path"].split("/")[1]), [f], {"source_kind": "data_draft" if "_draft" in f["rel_path"] else "data_original"})
    if F27_PLOTS in by_path:
        p = by_path[F27_PLOTS]
        p.update(classification="parsed", parser="rig_telemetry", reason="Used because the Data workbook for this day is truncated at the source.")
        add("rig_telemetry", _slug("2023_08_27_fallback"), [p], {"source_kind": "plots_copy_fallback", "note": "Data workbook is truncated at the source. This Plots copy was used; its provenance is flagged by source_kind."})
    for f in by_parser["rig_compare"]:
        if f["rel_path"] == F27_PLOTS:
            continue
        day = f["rel_path"].split("/")[1]
        originals = data_for_day.get(day, [])
        if len(originals) != 1:
            f.update(classification="unsupported", parser=None, reason="No single Data workbook to compare against.")
            continue
        add("rig_compare", _slug(f["rel_path"]), [f, originals[0]])
    for f in by_parser["nlog"]:
        add("nlog", _slug(os.path.basename(f["rel_path"])), [f])
    for f in by_parser["nlog_compare"]:
        twin = by_path.get(f["rel_path"][:-4] + ".csv")
        if twin:
            add("nlog_compare", _slug(os.path.basename(f["rel_path"])), [f, twin])
    for parser in ("las", "hfts_survey"):
        for f in by_parser[parser]:
            add(parser, _slug(f["rel_path"]), [f])
    if by_parser["frac_map"]:
        add("frac_map", "all", by_parser["frac_map"])
    for f in by_parser["rock_props"]:
        add("rock_props", _slug(f["rel_path"]), [f])
    docs = by_parser["documents"]
    kinds = {f["rel_path"]: DOC_KIND.get(os.path.splitext(f["rel_path"])[1].lower(), "text") for f in docs}
    for i, b in enumerate(_batches(docs, lambda f: min(f["size_bytes"], 64 * 1024 * 1024) + 512 * 1024, 128 * 1024 * 1024)):
        add("documents", f"batch_{i:03d}", b, {"kinds": {m["rel_path"]: kinds[m["rel_path"]] for m in b}})
    add("attribution", "all", [])
    h5 = by_parser["fiber_samples"]
    if h5 and DEPTH_TABLE in by_path:
        table = by_path[DEPTH_TABLE]
        add("fiber_meta", "all", h5, {"depth_table": DEPTH_TABLE})
        tasks[-1]["members"] = [table, *h5]  # fingerprints depend on the depth table too
        for i, b in enumerate(_batches(sorted(h5, key=lambda f: f["rel_path"]), lambda f: 1, 40)):
            add("fiber_samples", f"batch_{i:03d}", b, {"depth_table": DEPTH_TABLE})
            tasks[-1]["members"] = [table, *b]
    for t in tasks:
        h = hashlib.sha256(PARSER_VERSIONS[t["parser"]].encode())
        if t["parser"] == "witsml_logs":
            h.update(str(cfg["run"].get("witsml_long", True)).encode())
        for m in t["members"]:
            h.update(m["rel_path"].encode())
            h.update(m["sha256"].encode())
            if not m.get("task_id"):
                m["task_id"] = t["task_id"]
        t["fingerprint"] = h.hexdigest()
    tasks.sort(key=lambda t: (SCOPE_ORDER.index(t["parser"]), t["task_id"]))
    return tasks, files
