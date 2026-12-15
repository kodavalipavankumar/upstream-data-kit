"""Build the join map page (ER diagrams, key table, join conditions) from results/keys.json. Writes results/oilgas_join_map.html.

Build the OILGAS_BRONZE join map page from verified key results (keys.json) and the table schemas.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import html
import json
import sys

from oilgas.schemas import SNOWFLAKE_TYPES, TABLES  # noqa: E402

SCR = str(RESULTS)
K = json.load(open(SCR + r"\keys.json"))
BY = {t.fq: t for t in TABLES.values()}
mm = lambda fq: fq.replace(".", "_")  # noqa: E731  Mermaid entity names cannot contain a dot
TYPE = {k: v.split("(")[0].replace("TIMESTAMP_NTZ", "timestamp").lower() for k, v in SNOWFLAKE_TYPES.items()}


def coltype(table, col):
    for c in BY[table].columns:
        if c[0] == col:
            return TYPE[c[1]]
    return "varchar"


FK = {(f["child"], f["col"]): f for f in K["fks"]}
SH = {(s["a"], s["a_col"], s["b"], s["b_col"]): s for s in K["shared"]}


def entity(table, joins=()):
    """Mermaid entity: primary key, foreign keys, and the join columns used in this diagram."""
    info = K["tables"][table]
    pk = info["pk"] or []
    fks = {c for (child, col) in FK if child == table and col != "source_rel_path" for c in col.split(", ")}
    lines, seen = [], set()
    for col in pk:
        keys = ["PK"] + (["FK"] if col in fks else [])
        note = ' "not verified: 2.3B rows"' if info["pk_status"] == "unverified" and col == pk[0] else ""
        lines.append(f"        {coltype(table, col)} {col.upper()} {', '.join(keys)}{note}")
        seen.add(col)
    for col in sorted(fks - seen):
        lines.append(f"        {coltype(table, col)} {col.upper()} FK")
        seen.add(col)
    for col in joins:
        if col not in seen:
            lines.append(f'        {coltype(table, col)} {col.upper()} "join key"')
            seen.add(col)
    if not pk:
        lines.append('        varchar NO_UNIQUE_KEY "no column set is unique"')
    return f"    {mm(table)} {{\n" + "\n".join(lines) + "\n    }"


def fk_edge(parent, child, col):
    return f'    {mm(parent)} ||--o{{ {mm(child)} : "{col.upper()}"'


def sh_edge(a, b, label):
    return f'    {mm(a)} }}o..o{{ {mm(b)} : "{label}"'


def cover(a, acol, b, bcol):
    s = SH[(a, acol, b, bcol)]
    return f"{s['matched']} of {s['a_keys']}"


DDR = [t for t in BY if t.startswith("VOLVE.DDR_") and t != "VOLVE.DDR_REPORT"]
WOBJ = ["VOLVE.WITSML_MESSAGE", "VOLVE.WITSML_BHA_RUN", "VOLVE.WITSML_TRAJECTORY", "VOLVE.WITSML_TUBULAR", "VOLVE.WITSML_WB_GEOMETRY", "VOLVE.WITSML_RIG", "VOLVE.WITSML_MUD_LOG"]
WCHILD = {"VOLVE.WITSML_TRAJECTORY_STATION": "VOLVE.WITSML_TRAJECTORY", "VOLVE.WITSML_TUBULAR_COMPONENT": "VOLVE.WITSML_TUBULAR", "VOLVE.WITSML_WB_GEOMETRY_SECTION": "VOLVE.WITSML_WB_GEOMETRY", "VOLVE.WITSML_RIG_PUMP": "VOLVE.WITSML_RIG", "VOLVE.WITSML_MUD_LOG_INTERVAL": "VOLVE.WITSML_MUD_LOG"}
WLOG = ["VOLVE.WITSML_LOG_CURVE", "VOLVE.WITSML_LOG_CHANNEL_MAP", "VOLVE.WITSML_DRILLING_TIME", "VOLVE.WITSML_DRILLING_DEPTH", "VOLVE.WITSML_CURVE_VALUE_TIME", "VOLVE.WITSML_CURVE_VALUE_DEPTH"]

SECTIONS = []

SECTIONS.append(("fracfocus", "FracFocus disclosures", "Every ingredient and water-source row belongs to one disclosure. Ingredient rows have no natural key: a purpose can appear without an ingredient, so the row is identified by its file and record number.",
 ["erDiagram", entity("FRACFOCUS.DISCLOSURE", ["api_10"]), entity("FRACFOCUS.REGISTRY_INGREDIENT"), entity("FRACFOCUS.WATER_SOURCE"),
  fk_edge("FRACFOCUS.DISCLOSURE", "FRACFOCUS.REGISTRY_INGREDIENT", "disclosure_id"), fk_edge("FRACFOCUS.DISCLOSURE", "FRACFOCUS.WATER_SOURCE", "disclosure_id")]))

ddr_lines = ["erDiagram", entity("VOLVE.DDR_REPORT", ["wellbore_norm", "npd_wellbore_number_alias"]), entity("VOLVE.PRODUCTION_DAILY", ["npd_wellbore_code"]), entity("VOLVE.PRODUCTION_MONTHLY")]
ddr_lines += [entity(t) for t in DDR] + [fk_edge("VOLVE.DDR_REPORT", t, "report_id") for t in DDR]
ddr_lines += [sh_edge("VOLVE.DDR_REPORT", "VOLVE.PRODUCTION_DAILY", f"WELLBORE_NORM {cover('VOLVE.PRODUCTION_DAILY', 'wellbore_norm', 'VOLVE.DDR_REPORT', 'wellbore_norm')}"),
              sh_edge("VOLVE.DDR_REPORT", "VOLVE.PRODUCTION_MONTHLY", f"WELLBORE_NORM {cover('VOLVE.PRODUCTION_MONTHLY', 'wellbore_norm', 'VOLVE.DDR_REPORT', 'wellbore_norm')}")]
SECTIONS.append(("volve-reports", "Volve daily reports and production", "Each daily drilling report is the parent of its activity, fluid, survey and other records, keyed by report and sequence. Production joins reports on the normalized wellbore name. Add a date condition, because one wellbore has many reports and many production days. The NPD numeric code confirms all 7 matched wellbores.", ddr_lines))

wo = ["erDiagram", entity("VOLVE.WITSML_WELL"), entity("VOLVE.WITSML_WELLBORE", ["wellbore_norm"]), entity("VOLVE.DDR_REPORT", ["wellbore_norm"])]
wo += [entity(t) for t in WOBJ] + [entity(c) for c in WCHILD]
wo += [fk_edge("VOLVE.WITSML_WELL", "VOLVE.WITSML_WELLBORE", "uid_well")] + [fk_edge("VOLVE.WITSML_WELLBORE", t, "uid_wellbore") for t in WOBJ] + [fk_edge(p, c, "uid_wellbore + parent_uid") for c, p in WCHILD.items()]
wo += [sh_edge("VOLVE.WITSML_WELLBORE", "VOLVE.DDR_REPORT", f"WELLBORE_NORM {cover('VOLVE.WITSML_WELLBORE', 'wellbore_norm', 'VOLVE.DDR_REPORT', 'wellbore_norm')}")]
SECTIONS.append(("witsml-objects", "Volve WITSML objects", "WITSML objects hang off the wellbore through its uid. A child record points to its parent object through UID_WELLBORE plus PARENT_UID, because the same object uid can appear on different wellbores. A wellbore reaches the daily reports only through WELLBORE_NORM, which matches 21 of 25 WITSML wellbores. 15/9-F-15 S and three test labels have no report.", wo))

wl = ["erDiagram", entity("VOLVE.WITSML_WELLBORE"), entity("VOLVE.WITSML_LOG_PART", ["log_key", "wellbore_norm"]), entity("VOLVE.DDR_REPORT", ["wellbore_norm"])]
wl += [entity(t, ["log_key", "wellbore_norm"] if t == "VOLVE.WITSML_DRILLING_TIME" else []) for t in WLOG]
wl += [fk_edge("VOLVE.WITSML_WELLBORE", "VOLVE.WITSML_LOG_PART", "uid_wellbore")] + [fk_edge("VOLVE.WITSML_LOG_PART", t, "part_id") for t in WLOG]
wl += [sh_edge("VOLVE.WITSML_DRILLING_TIME", "VOLVE.DDR_REPORT", f"WELLBORE_NORM {cover('VOLVE.WITSML_DRILLING_TIME', 'wellbore_norm', 'VOLVE.DDR_REPORT', 'wellbore_norm')}")]
SECTIONS.append(("witsml-logs", "Volve WITSML drilling logs", "Every measurement row points to the log file it came from through PART_ID. LOG_KEY groups the files of one logical log. Join drilling data to daily reports on WELLBORE_NORM plus the UTC day of INDEX_TIME_UTC.", wl))

hf = ["erDiagram", entity("HFTS2.LAS_FILE", ["well_id", "api_number"]), entity("HFTS2.LAS_CURVE"), entity("HFTS2.LAS_PARAMETER"), entity("HFTS2.LAS_VALUE"),
      entity("HFTS2.SURVEY_STATION", ["well_id"]), entity("HFTS2.ROCK_PROPERTY"), entity("HFTS2.FRACTURE_MAP"), entity("HFTS2.FIBER_FILE", ["fiber_well"]), entity("HFTS2.FIBER_PHASE_SAMPLE"), entity("HFTS2.FIBER_CHANNEL_DEPTH"), entity("FRACFOCUS.DISCLOSURE", ["api_10"])]
hf += [fk_edge("HFTS2.LAS_FILE", t, "las_file_id") for t in ["HFTS2.LAS_CURVE", "HFTS2.LAS_PARAMETER", "HFTS2.LAS_VALUE"]] + [fk_edge("HFTS2.FIBER_FILE", "HFTS2.FIBER_PHASE_SAMPLE", "file_id")]
hf += [sh_edge("HFTS2.LAS_FILE", "HFTS2.SURVEY_STATION", f"WELL_ID {cover('HFTS2.SURVEY_STATION', 'well_id', 'HFTS2.LAS_FILE', 'well_id')}"),
       sh_edge("HFTS2.LAS_FILE", "HFTS2.ROCK_PROPERTY", f"WELL_ID {cover('HFTS2.ROCK_PROPERTY', 'well_id', 'HFTS2.LAS_FILE', 'well_id')}"),
       sh_edge("HFTS2.LAS_FILE", "HFTS2.FRACTURE_MAP", f"WELL_ID = MONITORED_WELL {cover('HFTS2.FRACTURE_MAP', 'monitored_well', 'HFTS2.LAS_FILE', 'well_id')}"),
       sh_edge("HFTS2.LAS_FILE", "HFTS2.FIBER_FILE", f"WELL_ID = FIBER_WELL {cover('HFTS2.FIBER_FILE', 'fiber_well', 'HFTS2.LAS_FILE', 'well_id')}"),
       sh_edge("HFTS2.FIBER_FILE", "HFTS2.FIBER_CHANNEL_DEPTH", "FIBER_WELL, B1H only"),
       sh_edge("HFTS2.LAS_FILE", "FRACFOCUS.DISCLOSURE", "API first 10 digits = API_10, wells B2H B3H B4H")]
SECTIONS.append(("hfts2", "HFTS-2 logs, surveys, fracture maps and fiber", "LAS curves, parameters and values belong to one LAS file. The well label (B2H and so on) ties surveys, rock properties, fracture maps and fiber files together. This is the only source that reaches another dataset: B2H, B3H and B4H match FracFocus by API number.", hf))

nl = ["erDiagram", entity("NLOG.DIRECTIONAL_SURVEY", ["uwi"]), entity("NLOG.STRATIGRAPHY", ["uwi", "strat_unit_cd"]), entity("NLOG.POROPERM", ["uwi", "strat_unit_cd"]), entity("NLOG.LAB_MEASUREMENT", ["uwi"]), entity("NLOG.GAS_COMPOSITION_SAMPLE", ["uwi"]), entity("NLOG.GAS_COMPOSITION_VALUE")]
nl += [fk_edge("NLOG.GAS_COMPOSITION_SAMPLE", "NLOG.GAS_COMPOSITION_VALUE", "sample_nr")]
nl += [sh_edge(t, "NLOG.DIRECTIONAL_SURVEY", f"UWI {cover(t, 'uwi', 'NLOG.DIRECTIONAL_SURVEY', 'uwi')}") for t in ["NLOG.STRATIGRAPHY", "NLOG.POROPERM", "NLOG.LAB_MEASUREMENT", "NLOG.GAS_COMPOSITION_SAMPLE"]]
nl += [sh_edge("NLOG.POROPERM", "NLOG.STRATIGRAPHY", f"STRAT_UNIT_CD {cover('NLOG.POROPERM', 'strat_unit_cd', 'NLOG.STRATIGRAPHY', 'strat_unit_cd')}")]
SECTIONS.append(("nlog", "NLOG Dutch borehole data", "The NLOG tables share the borehole UWI. Survey, stratigraphy and plug rows are identified by file and record number. Gas components belong to one gas sample. NLOG has no identifier in common with any other source.", nl))

dc = ["erDiagram", entity("DOCUMENTS.SOURCE_ATTRIBUTION"), entity("DOCUMENTS.DOCUMENT", ["wellbore_norm", "hfts_well_id", "rig_hole"]), entity("DOCUMENTS.DOCUMENT_TEXT"), entity("VOLVE.DDR_REPORT"), entity("RIG_OPERATIONS.RIG_TELEMETRY", ["hole", "report_day"]), entity("RIG_OPERATIONS.WORKBOOK_COMPARISON")]
dc += [fk_edge("DOCUMENTS.SOURCE_ATTRIBUTION", "DOCUMENTS.DOCUMENT", "source_dataset"), fk_edge("DOCUMENTS.DOCUMENT", "DOCUMENTS.DOCUMENT_TEXT", "doc_id"), fk_edge("VOLVE.DDR_REPORT", "DOCUMENTS.DOCUMENT", "ddr_report_id")]
dc += [sh_edge("DOCUMENTS.DOCUMENT", "RIG_OPERATIONS.RIG_TELEMETRY", f"RIG_HOLE = HOLE {cover('DOCUMENTS.DOCUMENT', 'rig_hole', 'RIG_OPERATIONS.RIG_TELEMETRY', 'hole')}")]
SECTIONS.append(("documents-rig", "Documents and UT-GOM2-2 rig data", "Each daily drilling report has a PDF and an HTML document, so one report joins to two DOCUMENT rows; filter on PREFERRED_FOR_RETRIEVAL to keep one. Rig telemetry links only to rig documents, by hole. Hole plus timestamp is not unique, because adjacent day files repeat the midnight row.", dc))

ct = ["erDiagram", entity("CONTROL.TASK_RUN"), entity("CONTROL.SOURCE_FILE"), entity("CONTROL.OUTPUT_FILE"), entity("CONTROL.DATA_QUALITY_ISSUE"), '    ANY_DATA_TABLE {\n        varchar SOURCE_REL_PATH FK\n    }']
ct += [fk_edge("CONTROL.TASK_RUN", "CONTROL.SOURCE_FILE", "task_id"), fk_edge("CONTROL.TASK_RUN", "CONTROL.OUTPUT_FILE", "task_id"), fk_edge("CONTROL.SOURCE_FILE", "CONTROL.DATA_QUALITY_ISSUE", "rel_path = source_rel_path"), fk_edge("CONTROL.SOURCE_FILE", "ANY_DATA_TABLE", "rel_path = source_rel_path")]
lineage = [f for f in K["fks"] if f["col"] == "source_rel_path" and f["parent"] == "CONTROL.SOURCE_FILE" and f["child"] != "CONTROL.DATA_QUALITY_ISSUE"]
SECTIONS.append(("lineage", "Lineage tables", f"Any table with SOURCE_REL_PATH ({len(lineage)} tables, all with 0 orphans) traces each row back to its original file, its hash and the task that converted it. The issue log has no unique key: one file can log the same code at many locations.", ct))

overview = """flowchart LR
    FF["FracFocus<br/>disclosures"]
    HF["HFTS-2<br/>logs, maps, fiber"]
    VR["Volve daily<br/>reports"]
    VP["Volve<br/>production"]
    VW["Volve WITSML<br/>drilling data"]
    NL["NLOG<br/>boreholes"]
    RG["UT-GOM2-2<br/>rig telemetry"]
    DC["Documents"]
    HF ---|"API number, 3 wells"| FF
    VR ---|"WELLBORE_NORM + date"| VP
    VR ---|"WELLBORE_NORM + date"| VW
    DC ---|"DDR_REPORT_ID"| VR
    DC ---|"HFTS_WELL_ID"| HF
    DC ---|"RIG_HOLE"| RG"""

# Key table rows
rows_html = []
links = {}
for f in K["fks"]:
    if f["col"] == "source_rel_path" and f["parent"] == "CONTROL.SOURCE_FILE":
        continue
    links.setdefault(f["child"], []).append(f"{f['col'].upper()} &rarr; {f['parent']}")
    links.setdefault(f["parent"], []).append(f"&larr; {f['child']}")
for s in K["shared"]:
    links.setdefault(s["a"], []).append(f"{s['a_col'].upper()} ~ {s['b']}")
for name in sorted(K["tables"]):
    info = K["tables"][name]
    pk = info["pk"] or []
    if info["pk_status"] == "unverified":
        chip, label = "warn", "Not verified"
    elif not pk:
        chip, label = "none", "No unique key"
    elif set(pk) & {"source_record_no", "source_row"}:
        chip, label = "row", "Row locator"
    else:
        chip, label = "ok", "Unique, verified"
    pk_txt = ", ".join(c.upper() for c in pk) or "&mdash;"
    lk = "<br>".join(sorted(set(links.get(name, [])))) or '<span class="muted">none</span>'
    rows_html.append(f'<tr data-q="{name.lower()}"><td class="mono">{name}</td><td class="num">{info["rows"]:,}</td><td class="mono">{pk_txt}</td><td><span class="chip {chip}">{label}</span></td><td class="mono small">{lk}</td></tr>')

# Join recipes
recipes = []
seen = set()
for f in K["fks"]:
    if f["col"] == "source_rel_path" and f["parent"] == "CONTROL.SOURCE_FILE":
        continue
    on = " AND ".join(f"{f['child']}.{a.upper()} = {f['parent']}.{b.upper()}" for a, b in zip(f["col"].split(", "), f["parent_col"].split(", ")))
    if on in seen:
        continue
    seen.add(on)
    checked = f"0 orphans among {f['distinct_child_keys']:,} keys" if not f["orphan_keys"] else f"{f['orphan_keys']} orphan keys"
    checked += "; parent key unique" if not f.get("parent_duplicate_keys") else f"; parent key repeats {f['parent_duplicate_keys']} times"
    recipes.append((f"{f['child']} {f['parent']}".lower(), "Foreign key", on, checked))
for s in K["shared"]:
    acol = s["a_col"].upper() if "(" not in s["a_col"] else f"LEFT({s['a']}.API_NUMBER, 10)"
    left = f"{s['a']}.{acol}" if "(" not in s["a_col"] else acol
    on = f"{left} = {s['b']}.{s['b_col'].upper()}"
    checked = "B2H, B3H and B4H match; B5PH and B6S have no disclosure" if "(" in s["a_col"] else f"{s['matched']:,} of {s['a_keys']:,} values match"
    recipes.append((f"{s['a']} {s['b']} api".lower(), "Shared key", on, checked))
recipe_html = "\n".join(f'<tr data-q="{q}"><td><span class="chip {"ok" if kind == "Foreign key" else "row"}">{kind}</span></td><td class="mono on"><code>{html.escape(on)}</code></td><td class="small">{cov}</td><td><button type="button" class="copy" data-copy="{html.escape(on)}" aria-label="Copy join condition">Copy</button></td></tr>' for q, kind, on, cov in recipes)

n_tables = len(K["tables"])
n_verified = sum(1 for t in K["tables"].values() if t["pk_status"] == "verified")
n_fk = len([f for f in K["fks"]])
toc = "".join(f'<a href="#{sid}">{title}</a>' for sid, title, _d, _l in SECTIONS)
sections_html = "\n".join(f'''<section id="{sid}"><h2>{title}</h2><p>{desc}</p><div class="diagram"><pre class="mermaid">
{html.escape(chr(10).join(lines), quote=False)}
</pre></div></section>''' for sid, title, desc, lines in SECTIONS)

page = f'''<title>OILGAS_BRONZE Join Map</title>
<meta name="claude:viewport-fit-sides" content="cover">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap">
<style>
/* Layout: one reading column; diagrams and tables scroll sideways inside their own frames. */
:root {{
  --bg: #f6f7f8; --surface: #ffffff; --fg: #17202a; --muted: #5b6672; --line: #d5dbe1;
  --accent: #0f6a86; --ok: #1d7a46; --ok-bg: #e3f3ea; --row: #2c5a9e; --row-bg: #e5edf8; --warn: #8a5a00; --warn-bg: #fbefd6; --none: #6b7280; --none-bg: #eceef1;
  --font-body: "IBM Plex Sans", "Segoe UI", system-ui, sans-serif; --font-mono: "IBM Plex Mono", ui-monospace, Consolas, monospace;
}}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{
  --bg: #11161b; --surface: #182029; --fg: #e4e9ee; --muted: #9aa6b2; --line: #2c3742;
  --accent: #5bb6d4; --ok: #6fcf97; --ok-bg: #173225; --row: #8fb4ec; --row-bg: #1b2a40; --warn: #f2c46b; --warn-bg: #3a2c10; --none: #a3acb7; --none-bg: #262d36; color-scheme: dark; }} }}
:root[data-theme="dark"] {{
  --bg: #11161b; --surface: #182029; --fg: #e4e9ee; --muted: #9aa6b2; --line: #2c3742;
  --accent: #5bb6d4; --ok: #6fcf97; --ok-bg: #173225; --row: #8fb4ec; --row-bg: #1b2a40; --warn: #f2c46b; --warn-bg: #3a2c10; --none: #a3acb7; --none-bg: #262d36; color-scheme: dark; }}
body {{ background: var(--bg); color: var(--fg); font-family: var(--font-body); font-size: 15px; line-height: 1.55; }}
.wrap {{ max-width: 1180px; margin: 0 auto; padding-block: 28px 64px; padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); display: grid; gap: 36px; }}
header {{ display: grid; gap: 10px; }}
.eyebrow {{ font-family: var(--font-mono); font-size: 12px; letter-spacing: .06em; text-transform: uppercase; color: var(--accent); }}
h1 {{ font-size: clamp(26px, 4vw, 34px); line-height: 1.15; margin: 0; text-wrap: balance; font-weight: 600; }}
h2 {{ font-size: 20px; margin: 0; font-weight: 600; text-wrap: balance; }}
p {{ margin: 0; max-width: 72ch; }}
.muted {{ color: var(--muted); }}
.facts {{ display: flex; flex-wrap: wrap; gap: 8px 22px; font-size: 14px; color: var(--muted); }}
.facts b {{ color: var(--fg); font-variant-numeric: tabular-nums; font-weight: 600; }}
.legend {{ display: flex; flex-wrap: wrap; gap: 10px 26px; font-size: 13.5px; align-items: center; }}
.legend svg {{ vertical-align: middle; color: var(--fg); }}
nav.toc {{ display: flex; flex-wrap: wrap; gap: 6px; }}
nav.toc a {{ font-size: 13px; color: var(--fg); text-decoration: none; border: 1px solid var(--line); border-radius: 999px; padding: 4px 11px; background: var(--surface); }}
nav.toc a:hover, nav.toc a:focus-visible {{ border-color: var(--accent); color: var(--accent); outline: none; }}
section {{ display: grid; gap: 12px; scroll-margin-top: 16px; }}
.diagram {{ background: var(--surface); border: 1px solid var(--line); border-radius: 8px; overflow-x: auto; padding: 14px; }}
.diagram pre.mermaid {{ margin: 0; min-width: 640px; background: transparent; }}
.tablewrap {{ overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; background: var(--surface); }}
table {{ border-collapse: collapse; width: 100%; font-size: 13.5px; }}
th, td {{ text-align: left; padding: 8px 12px; border-bottom: 1px solid var(--line); vertical-align: top; }}
th {{ font-weight: 600; font-size: 12px; letter-spacing: .04em; text-transform: uppercase; color: var(--muted); position: sticky; top: 0; background: var(--surface); }}
tr:last-child td {{ border-bottom: 0; }}
.mono {{ font-family: var(--font-mono); font-size: 12.5px; }}
.small {{ font-size: 12.5px; }}
.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
.chip {{ display: inline-block; font-size: 11.5px; font-weight: 500; padding: 2px 8px; border-radius: 4px; white-space: nowrap; }}
.chip.ok {{ color: var(--ok); background: var(--ok-bg); }}
.chip.row {{ color: var(--row); background: var(--row-bg); }}
.chip.warn {{ color: var(--warn); background: var(--warn-bg); }}
.chip.none {{ color: var(--none); background: var(--none-bg); }}
code {{ font-family: var(--font-mono); font-size: 12.5px; word-break: break-word; }}
.search {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
.search label {{ font-weight: 500; }}
.search input {{ font: inherit; font-size: 14px; padding: 7px 10px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface); color: var(--fg); min-width: 0; width: min(340px, 100%); }}
.search input:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 1px; }}
button.copy {{ font: inherit; font-size: 12px; padding: 3px 10px; border-radius: 5px; border: 1px solid var(--line); background: transparent; color: var(--fg); cursor: pointer; }}
button.copy:hover, button.copy:focus-visible {{ border-color: var(--accent); color: var(--accent); outline: none; }}
.note {{ border-left: 3px solid var(--accent); padding: 4px 0 4px 12px; font-size: 14px; }}
@media (prefers-reduced-motion: reduce) {{ * {{ scroll-behavior: auto !important; }} }}
</style>
<div class="wrap">
<header>
  <div class="eyebrow">OILGAS_BRONZE &middot; keys and joins</div>
  <h1>Which columns join which tables</h1>
  <p>Every key and join below was tested against the converted data. <code>load_snowflake.py</code> declares them in Snowflake as informational constraints (RELY when they hold); Snowflake does not enforce them.</p>
  <p>Tables are named <code>SCHEMA.TABLE</code> in the bronze database <code>OILGAS_BRONZE</code>, one schema per source. Diagrams write the dot as an underscore: <code>VOLVE_DDR_REPORT</code> is <code>VOLVE.DDR_REPORT</code>. The gold star schema built on these tables is described in <code>docs/DATA_FLOW.md</code>.</p>
  <div class="facts"><span><b>{n_tables}</b> tables</span><span><b>{n_verified}</b> with a verified unique key</span><span><b>{n_fk}</b> foreign-key paths, <b>0</b> orphans</span><span><b>1</b> link between datasets</span></div>
  <div class="legend" aria-label="Legend">
    <span><svg width="64" height="12" viewBox="0 0 64 12" aria-hidden="true"><line x1="2" y1="6" x2="62" y2="6" stroke="currentColor" stroke-width="1.6"/></svg> Foreign key: every child value exists in the parent</span>
    <span><svg width="64" height="12" viewBox="0 0 64 12" aria-hidden="true"><line x1="2" y1="6" x2="62" y2="6" stroke="currentColor" stroke-width="1.6" stroke-dasharray="5 4"/></svg> Shared key: not unique on either side; label shows how many values match</span>
  </div>
  <nav class="toc" aria-label="Sections"><a href="#overview">Overview</a>{toc}<a href="#keys">All keys</a><a href="#recipes">Join conditions</a></nav>
</header>

<section id="overview"><h2>How the datasets connect</h2>
<p>Inside a dataset, tables join freely. Between datasets, the only real identifier is the API number shared by three HFTS-2 wells and FracFocus. Volve, NLOG and the Gulf of Mexico rig data share no identifier, so any join between them would invent matches.</p>
<div class="diagram"><pre class="mermaid">
{html.escape(overview, quote=False)}
</pre></div></section>

{sections_html}

<section id="keys"><h2>All keys</h2>
<p>A <span class="chip ok">Unique, verified</span> key had no duplicates and no nulls. A <span class="chip row">Row locator</span> is the source file plus its record or row number, used where the data has no natural key.</p>
<div class="search"><label for="q">Filter tables and joins</label><input id="q" type="search" placeholder="Try DDR, VOLVE.DDR_REPORT, FRACFOCUS" autocomplete="off"></div>
<div class="tablewrap"><table id="keys-table"><thead><tr><th>Table</th><th class="num">Rows</th><th>Primary key</th><th>Status</th><th>Links</th></tr></thead><tbody>
{chr(10).join(rows_html)}
</tbody></table></div></section>

<section id="recipes"><h2>Join conditions</h2>
<p>Copy a condition into an <code>ON</code> clause. All tables are in <code>OILGAS_BRONZE</code>; run <code>USE DATABASE OILGAS_BRONZE</code> first. Shared keys need an extra condition, usually a date, to avoid multiplying rows.</p>
<div class="tablewrap"><table id="recipes-table"><thead><tr><th>Type</th><th>Condition</th><th>Checked</th><th></th></tr></thead><tbody>
{recipe_html}
</tbody></table></div>
<p class="note">Not shown: every table also carries LOAD_TASK_ID, the conversion task that wrote the row. It identifies a load and is not a business join.</p>
</section>
</div>
<script>
(function () {{
  var q = document.getElementById("q");
  function apply() {{
    var v = q.value.trim().toLowerCase();
    document.querySelectorAll("#keys-table tbody tr, #recipes-table tbody tr").forEach(function (tr) {{
      tr.hidden = v && tr.getAttribute("data-q").indexOf(v) === -1;
    }});
  }}
  q.addEventListener("input", apply);
  document.querySelectorAll("button.copy").forEach(function (b) {{
    b.addEventListener("click", function () {{
      var text = b.getAttribute("data-copy");
      var done = function () {{ b.textContent = "Copied"; setTimeout(function () {{ b.textContent = "Copy"; }}, 1400); }};
      try {{
        navigator.clipboard.writeText(text).then(done, function () {{ select(b); }});
      }} catch (e) {{ select(b); }}
    }});
  }});
  function select(b) {{
    var code = b.closest("tr").querySelector("code");
    var r = document.createRange(); r.selectNodeContents(code);
    var s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
    b.textContent = "Press Ctrl+C";
  }}
}})();
</script>
'''
out = SCR + r"\oilgas_join_map.html"
import os
os.makedirs(os.path.dirname(out), exist_ok=True)
open(out, "w", encoding="utf-8").write(page)
print(out, len(page), "bytes;", len(SECTIONS) + 1, "diagrams;", len(recipes), "join conditions")
