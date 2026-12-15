"""Verify candidate primary keys, foreign keys and shared-key joins for the bronze tables (OILGAS_BRONZE.<SCHEMA>.<TABLE>)
against the converted data. Writes results/keys.json.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import json
import sys
import time

from oilgas.common import load_config  # noqa: E402
from oilgas.schemas import TABLES  # noqa: E402
import validate  # noqa: E402

OUT = str(RESULTS / "keys.json")
con = validate.open_duckdb(load_config())
D = "OILGAS_BRONZE."
BIG = {"VOLVE.WITSML_CURVE_VALUE_TIME", "VOLVE.WITSML_CURVE_VALUE_DEPTH"}
DDR = [t.fq for t in TABLES.values() if t.fq.startswith("VOLVE.DDR_") and t.fq != "VOLVE.DDR_REPORT"]
WOBJ = ["VOLVE.WITSML_MESSAGE", "VOLVE.WITSML_BHA_RUN", "VOLVE.WITSML_TRAJECTORY", "VOLVE.WITSML_TUBULAR", "VOLVE.WITSML_WB_GEOMETRY", "VOLVE.WITSML_RIG", "VOLVE.WITSML_MUD_LOG"]
WCHILD = {"VOLVE.WITSML_TRAJECTORY_STATION": "VOLVE.WITSML_TRAJECTORY", "VOLVE.WITSML_TUBULAR_COMPONENT": "VOLVE.WITSML_TUBULAR", "VOLVE.WITSML_WB_GEOMETRY_SECTION": "VOLVE.WITSML_WB_GEOMETRY", "VOLVE.WITSML_RIG_PUMP": "VOLVE.WITSML_RIG", "VOLVE.WITSML_MUD_LOG_INTERVAL": "VOLVE.WITSML_MUD_LOG"}
ROWKEY = ["source_rel_path", "source_record_no"]

PK_CANDIDATES = {
    "CONTROL.SOURCE_FILE": [["rel_path"]], "CONTROL.TASK_RUN": [["task_id"]], "CONTROL.OUTPUT_FILE": [["file_rel_path"]], "CONTROL.DATA_QUALITY_ISSUE": [],
    "DOCUMENTS.SOURCE_ATTRIBUTION": [["source_dataset"]], "DOCUMENTS.DOCUMENT": [["doc_id"]], "DOCUMENTS.DOCUMENT_TEXT": [["doc_id", "location", "chunk_index"]],
    "FRACFOCUS.DISCLOSURE": [["disclosure_id"]], "FRACFOCUS.REGISTRY_INGREDIENT": [["ingredients_id"], ["disclosure_id", "purpose_id", "ingredients_id"], ROWKEY], "FRACFOCUS.WATER_SOURCE": [["water_source_id"]],
    "VOLVE.PRODUCTION_DAILY": [["wellbore_norm", "prod_date"]], "VOLVE.PRODUCTION_MONTHLY": [["wellbore_norm", "prod_year", "prod_month"]], "VOLVE.DDR_REPORT": [["report_id"]],
    **{t: [["report_id", "seq"]] for t in DDR},
    "VOLVE.WITSML_WELL": [["uid"], ["uid", "source_rel_path"]], "VOLVE.WITSML_WELLBORE": [["uid"], ["uid", "source_rel_path"]],
    **{t: [["uid"], ["uid_wellbore", "uid"], ["uid", "source_rel_path"]] for t in WOBJ},
    **{t: [["parent_uid", "uid"], ["parent_uid", "uid", "source_rel_path"]] for t in WCHILD},
    "VOLVE.WITSML_LOG_PART": [["part_id"]], "VOLVE.WITSML_LOG_CURVE": [["part_id", "position"]], "VOLVE.WITSML_LOG_CHANNEL_MAP": [["part_id", "canonical_channel"]],
    "VOLVE.WITSML_DRILLING_TIME": [["part_id", "index_time_utc"]], "VOLVE.WITSML_DRILLING_DEPTH": [["part_id", "index_depth"]],
    "VOLVE.WITSML_CURVE_VALUE_TIME": [["part_id", "index_time_utc", "mnemonic"]], "VOLVE.WITSML_CURVE_VALUE_DEPTH": [["part_id", "index_depth", "mnemonic"]],
    "RIG_OPERATIONS.RIG_TELEMETRY": [["hole", "ts_local"], ["source_rel_path", "source_row"]], "RIG_OPERATIONS.WORKBOOK_COMPARISON": [["companion_rel_path"]],
    "HFTS2.LAS_FILE": [["las_file_id"]], "HFTS2.LAS_CURVE": [["las_file_id", "position"]], "HFTS2.LAS_PARAMETER": [["las_file_id", "section", "mnemonic"]], "HFTS2.LAS_VALUE": [["las_file_id", "data_section", "record_no", "mnemonic"]],
    "HFTS2.SURVEY_STATION": [["source_rel_path", "sheet_name", "source_row"]], "HFTS2.FRACTURE_MAP": [["monitored_well", "stage"]], "HFTS2.ROCK_PROPERTY": [["well_id", "depth_md_ft"], ROWKEY],
    "HFTS2.FIBER_FILE": [["file_id"]], "HFTS2.FIBER_CHANNEL_DEPTH": [["fiber_well", "channel"]], "HFTS2.FIBER_PHASE_SAMPLE": [["file_id", "sample_time_utc", "locus"]],
    "NLOG.DIRECTIONAL_SURVEY": [["uwi", "stelsel", "ah_depth"], ROWKEY], "NLOG.STRATIGRAPHY": [ROWKEY], "NLOG.POROPERM": [ROWKEY],
    "NLOG.LAB_MEASUREMENT": [["measurement_kind", "sample_nr", "measurement_nr", "measured_value_nr"], ROWKEY], "NLOG.GAS_COMPOSITION_SAMPLE": [["sample_nr"], ROWKEY], "NLOG.GAS_COMPOSITION_VALUE": [["sample_nr", "component"], ["source_record_no", "component"]],
}
FKS = [("FRACFOCUS.REGISTRY_INGREDIENT", "disclosure_id", "FRACFOCUS.DISCLOSURE", "disclosure_id"), ("FRACFOCUS.WATER_SOURCE", "disclosure_id", "FRACFOCUS.DISCLOSURE", "disclosure_id")]
FKS += [(t, "report_id", "VOLVE.DDR_REPORT", "report_id") for t in DDR]
FKS += [("VOLVE.WITSML_WELLBORE", "uid_well", "VOLVE.WITSML_WELL", "uid"), ("VOLVE.WITSML_LOG_PART", "uid_wellbore", "VOLVE.WITSML_WELLBORE", "uid")]
FKS += [(t, "uid_wellbore", "VOLVE.WITSML_WELLBORE", "uid") for t in WOBJ]
# WITSML uids repeat across wellbores (VOLVE.WITSML_RIG.UID has 2 repeated values), so a parent object is
# identified by (UID_WELLBORE, UID), and its children must point at both columns.
FKS += [(c, ["uid_wellbore", "parent_uid"], p, ["uid_wellbore", "uid"]) for c, p in WCHILD.items()]
FKS += [(t, "part_id", "VOLVE.WITSML_LOG_PART", "part_id") for t in ["VOLVE.WITSML_LOG_CURVE", "VOLVE.WITSML_LOG_CHANNEL_MAP", "VOLVE.WITSML_DRILLING_TIME", "VOLVE.WITSML_DRILLING_DEPTH", "VOLVE.WITSML_CURVE_VALUE_TIME", "VOLVE.WITSML_CURVE_VALUE_DEPTH"]]
FKS += [("DOCUMENTS.DOCUMENT_TEXT", "doc_id", "DOCUMENTS.DOCUMENT", "doc_id"), ("DOCUMENTS.DOCUMENT", "ddr_report_id", "VOLVE.DDR_REPORT", "report_id"), ("DOCUMENTS.DOCUMENT", "source_dataset", "DOCUMENTS.SOURCE_ATTRIBUTION", "source_dataset"), ("DOCUMENTS.DOCUMENT_TEXT", "source_dataset", "DOCUMENTS.SOURCE_ATTRIBUTION", "source_dataset")]
FKS += [(t, "las_file_id", "HFTS2.LAS_FILE", "las_file_id") for t in ["HFTS2.LAS_CURVE", "HFTS2.LAS_PARAMETER", "HFTS2.LAS_VALUE"]]
FKS += [("HFTS2.FIBER_PHASE_SAMPLE", "file_id", "HFTS2.FIBER_FILE", "file_id"), ("RIG_OPERATIONS.WORKBOOK_COMPARISON", "original_rel_path", "CONTROL.SOURCE_FILE", "rel_path")]
FKS += [("CONTROL.SOURCE_FILE", "task_id", "CONTROL.TASK_RUN", "task_id"), ("CONTROL.OUTPUT_FILE", "task_id", "CONTROL.TASK_RUN", "task_id"), ("CONTROL.DATA_QUALITY_ISSUE", "source_rel_path", "CONTROL.SOURCE_FILE", "rel_path")]
for t in TABLES.values():
    cols = [c[0] for c in t.columns]
    if "source_rel_path" in cols and t.fq not in BIG and t.schema != "CONTROL":
        FKS.append((t.fq, "source_rel_path", "CONTROL.SOURCE_FILE", "rel_path"))
SHARED = [
    ("VOLVE.PRODUCTION_DAILY", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore; add a date condition"),
    ("VOLVE.PRODUCTION_MONTHLY", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore; add year and month"),
    ("VOLVE.WITSML_LOG_PART", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore; add a time condition"),
    ("VOLVE.WITSML_DRILLING_TIME", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore; join the UTC day to the report period"),
    ("VOLVE.WITSML_WELLBORE", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore"),
    ("VOLVE.WITSML_MESSAGE", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore"),
    ("DOCUMENTS.DOCUMENT", "wellbore_norm", "VOLVE.DDR_REPORT", "wellbore_norm", "Volve wellbore documents"),
    ("VOLVE.PRODUCTION_DAILY", "npd_wellbore_code", "VOLVE.DDR_REPORT", "npd_wellbore_number_alias", "NPD numeric wellbore code"),
    ("HFTS2.SURVEY_STATION", "well_id", "HFTS2.LAS_FILE", "well_id", "HFTS-2 well label"),
    ("HFTS2.ROCK_PROPERTY", "well_id", "HFTS2.LAS_FILE", "well_id", "HFTS-2 well label"),
    ("HFTS2.FRACTURE_MAP", "monitored_well", "HFTS2.LAS_FILE", "well_id", "HFTS-2 well label"),
    ("HFTS2.FIBER_FILE", "fiber_well", "HFTS2.LAS_FILE", "well_id", "HFTS-2 well label"),
    ("DOCUMENTS.DOCUMENT", "hfts_well_id", "HFTS2.LAS_FILE", "well_id", "HFTS-2 well documents"),
    ("HFTS2.LAS_FILE", "LEFT(api_number, 10)", "FRACFOCUS.DISCLOSURE", "api_10", "API number, first 10 digits"),
    ("NLOG.POROPERM", "uwi", "NLOG.DIRECTIONAL_SURVEY", "uwi", "NLOG UWI"),
    ("NLOG.STRATIGRAPHY", "uwi", "NLOG.DIRECTIONAL_SURVEY", "uwi", "NLOG UWI"),
    ("NLOG.LAB_MEASUREMENT", "uwi", "NLOG.DIRECTIONAL_SURVEY", "uwi", "NLOG UWI"),
    ("NLOG.GAS_COMPOSITION_SAMPLE", "uwi", "NLOG.DIRECTIONAL_SURVEY", "uwi", "NLOG UWI"),
    ("NLOG.GAS_COMPOSITION_VALUE", "sample_nr", "NLOG.GAS_COMPOSITION_SAMPLE", "sample_nr", "NLOG gas sample number"),
    ("NLOG.POROPERM", "strat_unit_cd", "NLOG.STRATIGRAPHY", "strat_unit_cd", "NLOG stratigraphic unit code"),
    ("DOCUMENTS.DOCUMENT", "rig_hole", "RIG_OPERATIONS.RIG_TELEMETRY", "hole", "UT-GOM2-2 hole"),
]

res = {"tables": {}, "fks": [], "shared": []}
t0 = time.time()
for t in TABLES.values():
    name = t.fq
    n = con.execute(f"SELECT COUNT(*) FROM {D}{name}").fetchone()[0]
    entry = {"rows": n, "pk": None, "pk_status": "none", "tried": []}
    for cand in PK_CANDIDATES.get(name, []):
        if name in BIG:
            entry.update(pk=cand, pk_status="unverified")
            break
        nulls = " OR ".join(f"{c} IS NULL" for c in cand)
        cols = ", ".join(cand)
        dup, nul = con.execute(f"SELECT (SELECT COUNT(*) FROM (SELECT {cols} FROM {D}{name} GROUP BY {cols} HAVING COUNT(*) > 1)), (SELECT COUNT(*) FROM {D}{name} WHERE {nulls})").fetchone()
        entry["tried"].append({"cols": cand, "duplicate_keys": dup, "null_rows": nul})
        if dup == 0 and nul == 0:
            entry.update(pk=cand, pk_status="verified")
            break
    res["tables"][name] = entry
    print(f"{name:40s} {n:>14,d} pk={entry['pk']} {entry['pk_status']} {time.time() - t0:.0f}s", flush=True)
def key_expr(cols):
    """One comparable value per key, NULL when any part is missing. A list means a multi-column key."""
    if isinstance(cols, str):
        return cols
    return "CASE WHEN " + " OR ".join(f"{c} IS NULL" for c in cols) + " THEN NULL ELSE " + " || '|' || ".join(f"CAST({c} AS VARCHAR)" for c in cols) + " END"


def col_name(cols):
    return cols if isinstance(cols, str) else ", ".join(cols)


# A foreign key needs two things: no child value missing from the parent (orphans), and a
# parent column that is unique, so each child row finds exactly one parent row.
for child, ccol, parent, pcol in FKS:
    ce, pe = key_expr(ccol), key_expr(pcol)
    orphans, nulls, total = con.execute(f"SELECT COUNT(*) FILTER (WHERE c.k IS NOT NULL AND p.k IS NULL), COUNT(*) FILTER (WHERE c.k IS NULL), COUNT(*) FROM (SELECT DISTINCT {ce} AS k FROM {D}{child}) c LEFT JOIN (SELECT DISTINCT {pe} AS k FROM {D}{parent}) p ON p.k = c.k").fetchone()
    parent_dups = con.execute(f"SELECT COUNT(*) FROM (SELECT {pe} AS k FROM {D}{parent} GROUP BY 1 HAVING k IS NOT NULL AND COUNT(*) > 1)").fetchone()[0]
    res["fks"].append({"child": child, "col": col_name(ccol), "parent": parent, "parent_col": col_name(pcol), "distinct_child_keys": total, "orphan_keys": orphans, "null_key": nulls > 0, "parent_duplicate_keys": parent_dups})
    print(f"FK {child}.{col_name(ccol)} -> {parent}.{col_name(pcol)}: {total} keys, {orphans} orphans, parent key repeats {parent_dups}", flush=True)
for a, acol, b, bcol, label in SHARED:
    ka, kb, both = con.execute(f"WITH x AS (SELECT DISTINCT {acol} AS k FROM {D}{a} WHERE {acol} IS NOT NULL), y AS (SELECT DISTINCT {bcol} AS k FROM {D}{b} WHERE {bcol} IS NOT NULL) SELECT (SELECT COUNT(*) FROM x), (SELECT COUNT(*) FROM y), (SELECT COUNT(*) FROM x JOIN y USING (k))").fetchone()
    res["shared"].append({"a": a, "a_col": acol, "b": b, "b_col": bcol, "label": label, "a_keys": ka, "b_keys": kb, "matched": both})
    print(f"JOIN {a}.{acol} ~ {b}.{bcol}: {both} of {ka} ({kb} on the other side)", flush=True)
json.dump(res, open(OUT, "w"), indent=1, default=str)
print("written", OUT, f"{time.time() - t0:.0f}s")
