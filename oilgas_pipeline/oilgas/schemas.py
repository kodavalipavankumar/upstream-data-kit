"""Single source of truth for output tables.

Parquet schemas, Snowflake DDL and the data dictionary are all generated from
this module, so they cannot drift apart. Timestamp convention: every timestamp
column is timezone-naive in Parquet and TIMESTAMP_NTZ in Snowflake. A *_utc column
holds UTC. A *_local column holds the wall-clock value as recorded, with an unknown
time zone. Offsets are preserved in the matching *_raw text column where present.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import pyarrow as pa

S, F, INT64, B, D = pa.string(), pa.float64(), pa.int64(), pa.bool_(), pa.date32()
TS = pa.timestamp("ms")

SNOWFLAKE_TYPES = {S: "VARCHAR", F: "FLOAT", INT64: "NUMBER(38,0)", B: "BOOLEAN", D: "DATE", TS: "TIMESTAMP_NTZ(3)"}
LOAD_COL = ("load_task_id", S, "Pipeline task that produced this row; used to replace rows safely on reload.")

UNRESOLVED = "Unit not declared in the source file (unresolved)."

SNOWFLAKE_RESERVED = set("ACCOUNT ALL ALTER AND ANY AS BETWEEN BY CASE CAST CHECK COLUMN CONNECT CONNECTION CONSTRAINT CREATE CROSS CURRENT CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER DATABASE DELETE DISTINCT DROP ELSE EXISTS FALSE FOLLOWING FOR FROM FULL GRANT GROUP GSCLUSTER HAVING ILIKE IN INCREMENT INNER INSERT INTERSECT INTO IS ISSUE JOIN LATERAL LEFT LIKE LOCALTIME LOCALTIMESTAMP MINUS NATURAL NOT NULL OF ON OR ORDER ORGANIZATION QUALIFY REGEXP REVOKE RIGHT RLIKE ROW ROWS SAMPLE SCHEMA SELECT SET SOME START TABLE TABLESAMPLE THEN TO TRIGGER TRUE TRY_CAST UNION UNIQUE UPDATE USING VALUES VIEW WHEN WHENEVER WHERE WITH".split())


@dataclass
class Table:
    schema: str
    name: str
    grain: str
    desc: str
    columns: list
    load_default: bool = True

    @property
    def fq(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def arrow(self) -> pa.Schema:
        return pa.schema([(c[0], c[1]) for c in self.columns] + [(LOAD_COL[0], LOAD_COL[1])])


TABLES: dict[str, Table] = {}


def T(schema, name, grain, desc, cols, load_default=True):
    t = Table(schema, name, grain, desc, cols, load_default)
    TABLES[t.fq] = t
    return t


def snake(name: str) -> str:
    """dTimStart -> dtim_start, codeIADC -> code_iadc, mdHoleStart -> md_hole_start."""
    name = name.replace("#", "_hash").replace("-", "_")
    name = re.sub(r"^([de])Tim", lambda m: m.group(1) + "tim_", name)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return re.sub(r"_+", "_", name).strip("_").lower()


def xml_columns(fields):
    """Expand XML field specs into typed columns; each num keeps its unit and each ts its raw text."""
    cols = []
    for path, kind in fields:
        c = colname(path)
        if kind == "ts":
            cols += [(c + "_raw", S, f"{path} as written, including UTC offset."),
                     (c + "_utc", TS, f"{path} converted to UTC.")]
        elif kind in ("num", "numd"):
            cols += [(c, F, f"{path} numeric value, in the unit given by {c}_uom; source null markers are NULL."),
                     (c + "_uom", S, f"Unit of {c} as written in the source.")]
            if kind == "numd":
                cols.append((c + "_datum", S, f"Depth datum of {c} as written in the source."))
        else:
            cols.append((c, S, f"{path} as written."))
    return cols


def colname(path: str) -> str:
    last = snake(path.split("/")[-1])
    last = last + "_name" if last.upper() in SNOWFLAKE_RESERVED else last
    return "run_" + last if "casing_liner_tubing_run/" in path else last


SRC = [("source_rel_path", S, "Original file path relative to OilGasDemo.")]
SRC_REC = SRC + [("source_record_no", INT64, "1-based data record number within the source file.")]

# ---------------------------------------------------------------- CONTROL
T("CONTROL", "SOURCE_FILE", "One row per file found under OilGasDemo.", "Every discovered source file, its fingerprint and how it was handled.", [
    ("rel_path", S, "Path relative to OilGasDemo."), ("source_group", S, "Top-level source family."),
    ("extension", S, "Lower-case file extension."), ("size_bytes", INT64, "File size in bytes."),
    ("mtime_utc", TS, "File modified time, UTC."), ("sha256", S, "SHA-256 of the file bytes."),
    ("classification", S, "parsed, document, duplicate, near_duplicate, supporting, unsupported, or excluded."),
    ("parser", S, "Parser assigned, when any."), ("reason", S, "Why it was not parsed, or what it duplicates."),
    ("duplicate_of", S, "Canonical rel_path for an excluded byte-identical copy."), ("task_id", S, "Task that processed it."),
    ("status", S, "complete, failed, pending, or not_applicable.")])
T("CONTROL", "TASK_RUN", "One row per pipeline task.", "Parser run status, fingerprints, timing and row counts.", [
    ("task_id", S, "Stable task id."), ("parser", S, "Parser name."), ("parser_version", S, "Parser version."),
    ("fingerprint", S, "Hash of source file hashes plus parser version."), ("status", S, "complete or failed."),
    ("started_utc", TS, "Start time, UTC."), ("finished_utc", TS, "End time, UTC."), ("duration_sec", F, "Elapsed seconds."),
    ("n_source_files", INT64, "Source files in this task."), ("rows_written_json", S, "JSON of rows written by table."), ("error", S, "Failure text, when failed.")])
T("CONTROL", "OUTPUT_FILE", "One row per Parquet file written.", "Local output files with row counts and hashes used for load reconciliation.", [
    ("table_name", S, "Bronze table, as SCHEMA.TABLE."), ("file_rel_path", S, "Path relative to the output root."), ("task_id", S, "Producing task."),
    ("n_rows", INT64, "Rows in the file."), ("size_bytes", INT64, "File size."), ("sha256", S, "SHA-256 of the file.")])
T("CONTROL", "DATA_QUALITY_ISSUE", "One row per logged issue. Repeats beyond the per-file cap are summarized in a final row with occurrence_count.", "Malformed, unsupported or ambiguous items found while parsing. Quarantined raw text is in raw_excerpt.", [
    ("severity", S, "error, warning, or info."), ("code", S, "Stable issue code."), ("source_rel_path", S, "Affected source file."),
    ("location", S, "Row, element or page location."), ("message", S, "Description."), ("raw_excerpt", S, "Bounded excerpt of the offending source text."),
    ("occurrence_count", INT64, "How many occurrences this row represents.")])

# ---------------------------------------------------------------- FRACFOCUS
T("FRACFOCUS", "DISCLOSURE", "One row per DisclosureId in DisclosureList_1.csv.", "FracFocus disclosure headers. An API number can have several disclosures. Disclosures are job-level summaries, not pumping telemetry.", [
    ("disclosure_id", S, "FracFocus DisclosureId; primary key."), ("job_start_date_raw", S, "JobStartDate as written."), ("job_start_date", D, "Parsed job start date."),
    ("job_end_date_raw", S, "JobEndDate as written."), ("job_end_date", D, "Parsed job end date."), ("api_number", S, "APINumber string as written (normally 14 digits)."),
    ("api_10", S, "First 10 digits of api_number: state, county and well."), ("state_name", S, "State."), ("county_name", S, "County."), ("operator_name", S, "Operator as submitted."),
    ("well_name", S, "Well name."), ("latitude", F, "Decimal degrees in the datum named by projection."), ("longitude", F, "Decimal degrees in the datum named by projection."),
    ("projection_raw", S, "Projection as written."), ("projection", S, "Upper-cased projection."), ("tvd", F, "True vertical depth. " + UNRESOLVED),
    ("total_base_water_volume_gal", F, "Total base water volume, gallons (per FracFocus readme)."), ("total_base_non_water_volume_gal", F, "Total base non-water volume, gallons (per FracFocus readme)."),
    ("ff_version", S, "FracFocus system version key."), ("federal_well", B, "Federal land or minerals."), ("indian_well", B, "Tribal land or minerals."), *SRC_REC])
T("FRACFOCUS", "REGISTRY_INGREDIENT", "One row per FracFocusRegistry record: a disclosure, purpose and ingredient combination as published. A purpose can have a row with no ingredient.", "Ingredient records. Supplier is the listed product supplier and is not automatically the fracturing contractor.", [
    ("disclosure_id", S, "Joins FRACFOCUS.DISCLOSURE."), ("purpose_id", S, "PurposeId."), ("ingredients_id", S, "IngredientsId; NULL on purpose rows with no ingredient."),
    ("trade_name", S, "Product name."), ("supplier", S, "Listed product supplier."), ("supplier_key", S, "Supplier upper-cased with everything but A-Z and 0-9 removed, so case, spacing and punctuation variants group together. A matching key, not a verified company identity."), ("purpose", S, "Stated purpose of the product."),
    ("cas_number", S, "CASNumber as written."), ("ingredient_name", S, "Ingredient or chemical family."), ("ingredient_common_name", S, "FracFocus common name."),
    ("percent_high_additive", F, "Percent of ingredient in the product, top of range."), ("percent_hf_job", F, "Percent of ingredient in total HF volume, by mass."),
    ("ingredient_comment", S, "Comment."), ("ingredient_msds", B, "Listed on the MSDS."), ("mass_ingredient_lb", F, "Mass of ingredient, pounds (per FracFocus readme)."),
    ("claimant_company", S, "Company claiming trade secret."), *SRC_REC])
T("FRACFOCUS", "WATER_SOURCE", "One row per WaterSourceId.", "Water source records attached to disclosures.", [
    ("water_source_id", S, "WaterSourceId; primary key."), ("disclosure_id", S, "Joins FRACFOCUS.DISCLOSURE."), ("api_number", S, "API number as written."), ("state_name", S, "State."),
    ("county_name", S, "County."), ("operator_name", S, "Operator."), ("well_name", S, "Well."), ("description", S, "Water source description."), ("percent_of_water", F, "Percent of water from this source."), *SRC_REC])

# ---------------------------------------------------------------- VOLVE production
_SHEET = [("source_sheet", S, "Worksheet name."), ("source_row", INT64, "1-based worksheet row."), *SRC]
T("VOLVE", "PRODUCTION_DAILY", "One row per wellbore per day as published.", "Daily wellbore production sheet. The sheet declares only the choke unit.", [
    ("prod_date", D, "DATEPRD."), ("wellbore_code", S, "WELL_BORE_CODE."), ("npd_wellbore_code", S, "NPD_WELL_BORE_CODE."), ("npd_wellbore_name", S, "NPD_WELL_BORE_NAME."),
    ("wellbore_norm", S, "Normalized NPD wellbore name; the validated Volve join key."), ("npd_field_code", S, "NPD_FIELD_CODE."), ("npd_field_name", S, "NPD_FIELD_NAME."),
    ("npd_facility_code", S, "NPD_FACILITY_CODE."), ("npd_facility_name", S, "NPD_FACILITY_NAME."), ("on_stream_hrs", F, "Hours on stream."),
    ("avg_downhole_pressure", F, UNRESOLVED), ("avg_downhole_temperature", F, UNRESOLVED), ("avg_dp_tubing", F, UNRESOLVED), ("avg_annulus_press", F, UNRESOLVED),
    ("avg_choke_size_p", F, "Average choke size, unit in avg_choke_uom."), ("avg_choke_uom", S, "Choke unit as written."), ("avg_whp_p", F, UNRESOLVED), ("avg_wht_p", F, UNRESOLVED), ("dp_choke_size", F, UNRESOLVED),
    ("bore_oil_vol", F, "Oil volume. Undeclared on this sheet; see the monthly reconciliation in VALIDATION_REPORT."), ("bore_gas_vol", F, "Gas volume. Undeclared on this sheet."), ("bore_wat_vol", F, "Water volume. Undeclared on this sheet."), ("bore_wi_vol", F, "Water injection volume. Undeclared on this sheet."),
    ("flow_kind", S, "FLOW_KIND."), ("well_type", S, "WELL_TYPE."), *_SHEET])
T("VOLVE", "PRODUCTION_MONTHLY", "One row per wellbore per month as published.", "Monthly wellbore production sheet; units come from the sheet's own unit row.", [
    ("wellbore_name", S, "Wellbore name."), ("wellbore_norm", S, "Normalized wellbore name."), ("npd_code", S, "NPDCode."), ("prod_year", INT64, "Year."), ("prod_month", INT64, "Month."),
    ("on_stream_hrs", F, "Hours on stream."), ("oil_sm3", F, "Oil, Sm3."), ("gas_sm3", F, "Gas, Sm3."), ("water_sm3", F, "Water, Sm3."), ("gi_sm3", F, "Gas injection, Sm3."), ("wi_sm3", F, "Water injection, Sm3."), *_SHEET])

# ---------------------------------------------------------------- VOLVE daily drilling reports
DDR_SECTIONS = {
    "activity": ("DDR_ACTIVITY", "One row per reported activity interval.", [("dTimStart", "ts"), ("dTimEnd", "ts"), ("md", "numd"), ("phase", "str"), ("proprietaryCode", "str"), ("state", "str"), ("stateDetailActivity", "str"), ("comments", "str")]),
    "fluid": ("DDR_FLUID", "One row per reported mud check.", [("type", "str"), ("locationSample", "str"), ("dTim", "ts"), ("md", "numd"), ("presBopRating", "num"), ("mudClass", "str"), ("density", "num"), ("visFunnel", "num"), ("pv", "num"), ("yp", "num"), ("tempHthp", "num"), ("filtrateLtlp", "num"), ("filterCakeLtlp", "num")]),
    "surveyStation": ("DDR_SURVEY_STATION", "One row per reported survey station.", [("dTim", "ts"), ("md", "numd"), ("tvd", "numd"), ("incl", "num"), ("azi", "num")]),
    "porePressure": ("DDR_PORE_PRESSURE", "One row per reported pore pressure reading.", [("readingKind", "str"), ("dTim", "ts"), ("md", "numd"), ("equivalentMudWeight", "num")]),
    "equipFailureInfo": ("DDR_EQUIP_FAILURE", "One row per equipment failure recorded in a report.", [("dTim", "ts"), ("md", "numd"), ("equipClass", "str"), ("eTimMissProduction", "num"), ("dTimRepair", "ts"), ("description", "str")]),
    "bitRecord": ("DDR_BIT_RECORD", "One row per bit record in a report.", [("numBit", "str"), ("diaBit", "num"), ("manufacturer", "str"), ("codeMfg", "str"), ("codeIADC", "str"), ("condFinalInner", "str"), ("condFinalOuter", "str"), ("condFinalDull", "str"), ("condFinalLocation", "str"), ("condFinalBearing", "str"), ("condFinalGauge", "str"), ("condFinalOther", "str"), ("condFinalReason", "str"), ("comment", "str"), ("bitRun/eTimOpBit", "num"), ("bitRun/mdHoleStart", "num"), ("bitRun/mdHoleStop", "num"), ("bitRun/hrsDrilled", "num"), ("bitRun/totHrsDrilled", "num"), ("bitRun/mdTotHoleMade", "num"), ("bitRun/ropAv", "num"), ("bitRun/totRop", "num")]),
    "casing_liner_tubing": ("DDR_CASING", "One row per casing, liner or tubing item in a report.", [("type", "str"), ("od", "num"), ("id", "num"), ("weight", "num"), ("grade", "str"), ("connection", "str"), ("length", "num"), ("mdTop", "num"), ("mdBottom", "num"), ("casing_liner_tubing_run/casingType", "str"), ("casing_liner_tubing_run/description", "str"), ("casing_liner_tubing_run/dTimStart", "ts"), ("casing_liner_tubing_run/dTimEnd", "ts")]),
    "gasReadingInfo": ("DDR_GAS_READING", "One row per gas reading in a report.", [("dTim", "ts"), ("readingType", "str"), ("mdTop", "num"), ("tvdTop", "num"), ("gasHigh", "num"), ("meth", "num"), ("eth", "num"), ("prop", "num"), ("ibut", "num"), ("nbut", "num"), ("ipent", "num")]),
    "lithShowInfo": ("DDR_LITH_SHOW", "One row per lithology or show interval.", [("dTim", "ts"), ("mdTop", "num"), ("mdBottom", "num"), ("tvdTop", "num"), ("tvdBottom", "num"), ("lithology", "str"), ("show", "str")]),
    "stratInfo": ("DDR_STRAT", "One row per stratigraphy entry.", [("dTim", "ts"), ("mdTop", "num"), ("tvdTop", "num"), ("description", "str")]),
    "perfInfo": ("DDR_PERF", "One row per perforation interval.", [("dTimOpen", "ts"), ("dTimClose", "ts"), ("mdTop", "num"), ("mdBottom", "num")]),
    "coreInfo": ("DDR_CORE", "One row per core.", [("dTim", "ts"), ("coreNumber", "str"), ("mdTop", "num"), ("mdBottom", "num"), ("lenBarrel", "num"), ("lenRecovered", "num"), ("recoverPc", "num"), ("innerBarrelType", "str"), ("coreDescription", "str")]),
    "wellTestInfo": ("DDR_WELL_TEST", "One row per well test reported.", [("dTim", "ts"), ("testType", "str"), ("testNumber", "str"), ("mdTop", "num"), ("mdBottom", "num"), ("chokeOrificeSize", "num"), ("densityOil", "num"), ("densityWater", "num"), ("densityGas", "num"), ("flowRateOil", "num"), ("flowRateWater", "num"), ("flowRateGas", "num"), ("presShutIn", "num"), ("presFlowing", "num"), ("presBottom", "num"), ("gasOilRatio", "num"), ("waterOilRatio", "num"), ("chloride", "num"), ("carbonDioxide", "num"), ("hydrogenSulfide", "num"), ("volOilTotal", "num"), ("volGasTotal", "num"), ("volWaterTotal", "num"), ("volOilStored", "num")]),
    "logInfo": ("DDR_LOG_INFO", "One row per logging run.", [("runNumber", "str"), ("serviceCompany", "str"), ("mdTop", "num"), ("mdBottom", "num"), ("tool", "str"), ("tempBHST", "num"), ("eTimStatic", "num"), ("mdTempTool", "num")]),
}
DDR_KEY = [("report_id", S, "DDR file stem, for example 15_9_F_14_2008_06_13; joins VOLVE.DDR_REPORT."), ("seq", INT64, "Order of this record within its report."), ("wellbore_norm", S, "Normalized NPD wellbore name.")]
for _el, (_name, _grain, _fields) in DDR_SECTIONS.items():
    T("VOLVE", _name, _grain, f"Daily drilling report <{_el}> records.", DDR_KEY + xml_columns(_fields) + SRC)

DDR_STATUS = [("reportNo", "str"), ("dTim", "ts"), ("md", "numd"), ("tvd", "numd"), ("diaHole", "num"), ("dTimDiaHoleStart", "ts"), ("mdDiaHoleStart", "num"), ("strengthForm", "num"), ("mdStrengthForm", "num"), ("tvdStrengthForm", "num"), ("mdCsgLast", "num"), ("tvdCsgLast", "num"), ("presTestType", "str"), ("mdPlanned", "num"), ("distDrill", "num"), ("elevKelly", "num"), ("wellheadElevation", "num"), ("waterDepth", "num"), ("sum24Hr", "str"), ("forecast24Hr", "str"), ("ropCurrent", "num"), ("tightWell", "str"), ("hpht", "str"), ("avgPresBH", "num"), ("avgTempBH", "num"), ("fixedRig", "str"), ("mdKickoff", "num"), ("mdPlugTop", "num"), ("diaPilot", "num")]
DDR_BORE = [("dTimSpud", "ts"), ("dTimPreSpud", "ts"), ("dateDrillComplete", "str"), ("daysAhead", "str"), ("daysBehind", "str"), ("operator", "str"), ("drillContractor", "str")]
T("VOLVE", "DDR_REPORT", "One row per daily drilling report file.", "Report header and daily status. XML is the structured source; html_rel_path and pdf_rel_path are verified same-stem representations. Contractor and rig fields are as stated in the reports.", [
    ("report_id", S, "DDR file stem; primary key."), ("name_well", S, "nameWell as written."), ("name_wellbore", S, "nameWellbore as written."), ("wellbore_norm", S, "Normalized NPD wellbore name."),
    ("npd_wellbore_code_alias", S, "wellboreAlias with naming system 'NPD code'."), ("npd_wellbore_number_alias", S, "wellboreAlias with naming system 'NPD number'."), ("rig_name_npd", S, "rigAlias with naming system 'NPD Name'."), ("rig_code_npd", S, "rigAlias with naming system 'NPD code'."),
    ("report_period_start_raw", S, "dTimStart as written."), ("report_period_start_utc", TS, "dTimStart in UTC."), ("report_period_end_raw", S, "dTimEnd as written."), ("report_period_end_utc", TS, "dTimEnd in UTC."),
    ("report_date", D, "Date from the file stem, the reporting day label."), ("version_kind", S, "versionKind."), ("create_date_raw", S, "createDate as written."),
    *xml_columns(DDR_STATUS), *xml_columns(DDR_BORE), ("xml_rel_path", S, "XML source path."), ("html_rel_path", S, "HTML twin path."), ("pdf_rel_path", S, "PDF twin path.")])

# ---------------------------------------------------------------- VOLVE WITSML
WK = [("uid_well", S, "WITSML uidWell as written."), ("uid_wellbore", S, "WITSML uidWellbore as written."), ("uid", S, "WITSML object uid as written."), ("name_well", S, "nameWell as written."), ("name_wellbore", S, "nameWellbore as written."), ("wellbore_norm", S, "Normalized NPD wellbore name.")]
WITSML_OBJECTS = {
    "message": ("WITSML_MESSAGE", "One row per WITSML message object.", [("name", "str"), ("dTim", "ts"), ("md", "num"), ("typeMessage", "str"), ("messageText", "str")]),
    "bhaRun": ("WITSML_BHA_RUN", "One row per BHA run object.", [("name", "str"), ("tubular", "str"), ("dTimStart", "ts"), ("dTimStop", "ts"), ("numStringRun", "str")]),
    "trajectory": ("WITSML_TRAJECTORY", "One row per trajectory object.", [("name", "str"), ("dTimTrajStart", "ts"), ("dTimTrajEnd", "ts"), ("mdMn", "num"), ("mdMx", "num"), ("serviceCompany", "str"), ("magDeclUsed", "num"), ("gridCorUsed", "num"), ("aziVertSect", "num"), ("aziRef", "str")]),
    "tubular": ("WITSML_TUBULAR", "One row per tubular assembly object.", [("name", "str"), ("typeTubularAssy", "str")]),
    "wbGeometry": ("WITSML_WB_GEOMETRY", "One row per wellbore geometry object.", [("name", "str"), ("dTimReport", "ts"), ("mdBottom", "num"), ("gapAir", "num"), ("depthWaterMean", "num")]),
    "rig": ("WITSML_RIG", "One row per rig object.", [("name", "str"), ("owner", "str"), ("typeRig", "str"), ("typeDrawWorks", "str"), ("ratingDerrick", "num"), ("htDerrick", "num"), ("powerDrawWorks", "num")]),
    "mudLog": ("WITSML_MUD_LOG", "One row per mud log object.", [("name", "str"), ("dTim", "ts"), ("mudLogCompany", "str"), ("startMd", "num"), ("endMd", "num")]),
}
WITSML_CHILDREN = {
    "trajectoryStation": ("trajectory", "WITSML_TRAJECTORY_STATION", "One row per trajectory station.", [("dTimStn", "ts"), ("typeTrajStation", "str"), ("md", "num"), ("tvd", "num"), ("incl", "num"), ("azi", "num"), ("dispNs", "num"), ("dispEw", "num"), ("vertSect", "num"), ("dls", "num"), ("statusTrajStation", "str")]),
    "tubularComponent": ("tubular", "WITSML_TUBULAR_COMPONENT", "One row per tubular component.", [("typeTubularComp", "str"), ("sequence", "str"), ("id", "num"), ("od", "num"), ("len", "num"), ("vendor", "str"), ("configCon", "str")]),
    "wbGeometrySection": ("wbGeometry", "WITSML_WB_GEOMETRY_SECTION", "One row per geometry section.", [("typeHoleCasing", "str"), ("mdTop", "num"), ("mdBottom", "num"), ("tvdTop", "num"), ("tvdBottom", "num"), ("idSection", "num"), ("odSection", "num")]),
    "pump": ("rig", "WITSML_RIG_PUMP", "One row per rig pump.", [("index", "str"), ("manufacturer", "str"), ("model", "str"), ("typePump", "str"), ("idLiner", "num"), ("lenStroke", "num"), ("presMx", "num"), ("powHydMx", "num"), ("displacement", "num"), ("eff", "num")]),
    "geologyInterval": ("mudLog", "WITSML_MUD_LOG_INTERVAL", "One row per mud log geology interval.", [("typeLithology", "str"), ("mdTop", "num"), ("mdBottom", "num"), ("dTim", "ts"), ("ropAv", "num"), ("wobAv", "num"), ("tqAv", "num"), ("rpmAv", "num"), ("wtMudAv", "num"), ("ecdTdAv", "num")]),
}
PARENT = [("parent_uid", S, "Parent WITSML object uid.")]
ANGLE_TO_DEG = {"dega": 1.0, "rad": 57.29577951308232}  # WITSML plane-angle uoms found in Volve; others leave *_deg NULL
_TRAJ_DEG = [("incl_deg", F, "incl converted to degrees from incl_uom (some feeds publish radians); NULL when the unit is missing or unrecognized."),
             ("azi_deg", F, "azi converted to degrees from azi_uom (some feeds publish radians); NULL when the unit is missing or unrecognized.")]
for _el, (_name, _grain, _fields) in WITSML_OBJECTS.items():
    T("VOLVE", _name, _grain, f"WITSML <{_el}> objects. Private commonData fields are deliberately excluded.", WK + xml_columns(_fields) + SRC)
for _el, (_p, _name, _grain, _fields) in WITSML_CHILDREN.items():
    T("VOLVE", _name, _grain, f"WITSML <{_el}> records.", WK + PARENT + xml_columns(_fields) + (_TRAJ_DEG if _el == "trajectoryStation" else []) + SRC)
T("VOLVE", "WITSML_WELL", "One row per WITSML well object file.", "WITSML well objects. The same physical well can appear under several uids and feeds.", [
    ("uid", S, "uidWell as written."), ("name", S, "Well name."), ("field", S, "Field."), ("country", S, "Country."), ("block", S, "Block."), ("time_zone", S, "timeZone as written."), ("operator", S, "Operator."), ("purpose_well", S, "Purpose."),
    ("dtim_spud_raw", S, "dTimSpud as written."), ("dtim_spud_utc", TS, "Spud time, UTC."), ("water_depth", F, "Water depth."), ("water_depth_uom", S, "Unit."), ("latitude", F, "First wellLocation latitude."), ("longitude", F, "First wellLocation longitude."), ("location_crs", S, "wellCRS reference of that location."), ("folder_name", S, "Source folder; $47$ encodes a slash."), *SRC])
T("VOLVE", "WITSML_WELLBORE", "One row per WITSML wellbore object file.", "WITSML wellbore objects. name is used for wellbore_norm because nameWell and folder names disagree in some feeds.", [
    ("uid_well", S, "uidWell."), ("uid", S, "uidWellbore."), ("name_well", S, "nameWell."), ("name", S, "Wellbore name."), ("wellbore_norm", S, "Normalized NPD wellbore name."), ("parent_wellbore", S, "Parent name as written."), ("status_wellbore", S, "Status."), ("purpose_wellbore", S, "Purpose."), ("type_wellbore", S, "Type."), ("shape", S, "Shape."),
    ("dtim_kickoff_raw", S, "dTimKickoff as written."), ("dtim_kickoff_utc", TS, "Kickoff, UTC."), ("folder_name", S, "Well source folder."), ("wellbore_dir", S, "Numbered wellbore folder."), ("meta_uid_matches", B, "TRUE when the folder's MetaFileInfo lists this uid for this folder."), *SRC])

_LOGK = [("log_key", S, "uid_well|uid_wellbore|uid_log."), ("part_id", S, "Hash identifying the source XML file; joins VOLVE.WITSML_LOG_PART.")]
T("VOLVE", "WITSML_LOG_PART", "One row per WITSML log XML file. One logical log is usually split over many files.", "Log chunk headers, index definition and alignment checks.", [
    *_LOGK, ("uid_well", S, "uidWell."), ("uid_wellbore", S, "uidWellbore."), ("uid_log", S, "Log uid."), ("name_well", S, "nameWell."), ("name_wellbore", S, "nameWellbore."), ("wellbore_norm", S, "Normalized NPD wellbore name."), ("log_name", S, "Log name."), ("service_company", S, "serviceCompany."), ("index_kind", S, "time or depth."), ("index_type", S, "indexType as written."), ("index_curve", S, "indexCurve."), ("direction", S, "direction."), ("null_value_declared", S, "Log-level nullValue, when declared."), ("creation_date_raw", S, "creationDate."),
    ("index_first_raw", S, "First index value as written."), ("index_last_raw", S, "Last index value as written."), ("index_time_first_utc", TS, "First time index, UTC."), ("index_time_last_utc", TS, "Last time index, UTC."), ("index_depth_first", F, "First depth index."), ("index_depth_last", F, "Last depth index."), ("index_uom", S, "Depth index unit."), ("n_rows", INT64, "Data rows parsed."), ("n_rows_rejected", INT64, "Rows quarantined for wrong field counts."), ("n_mnemonics", INT64, "Mnemonics, including index."), ("n_index_out_of_order", INT64, "Index steps against the declared direction."), ("non_utc_offset_values", INT64, "Time index values not ending in Z."), ("is_drilling_log", B, "TRUE when at least two core channels were mapped."), ("file_bytes", INT64, "Source file size."), *SRC])
T("VOLVE", "WITSML_LOG_CURVE", "One row per curve per log XML file.", "Curve definitions, the unit in both places the file declares it, and per-file value statistics.", [
    *_LOGK, ("mnemonic", S, "Mnemonic as written."), ("position", INT64, "Position in mnemonicList."), ("unit_list_value", S, "Unit from unitList."), ("unit_curve_info", S, "Unit from logCurveInfo."), ("units_agree", B, "TRUE when both unit declarations match."), ("class_witsml", S, "classWitsml."), ("curve_description", S, "curveDescription."), ("type_log_data", S, "typeLogData."), ("null_value_declared", S, "Null marker that applied to this curve."), ("n_values", INT64, "Non-null values kept."), ("value_min", F, "Minimum."), ("value_max", F, "Maximum."), ("n_undeclared_sentinel", INT64, "Values equal to -999.25 where no null marker was declared; kept as values and flagged."), ("n_text_values", INT64, "Non-numeric values kept as text."), ("canonical_channel", S, "Canonical channel, when this curve was selected for one.")])
T("VOLVE", "WITSML_LOG_CHANNEL_MAP", "One row per canonical channel per log XML file.", "Which source curve fed each canonical channel and how its unit was treated.", [
    *_LOGK, ("canonical_channel", S, "Canonical channel."), ("source_mnemonic", S, "Selected source curve."), ("source_unit", S, "Unit as declared."), ("normalized_unit", S, "Target unit."), ("conversion_factor", F, "Multiply raw by this factor."), ("unit_status", S, "converted, identity, converted_assumed, or unresolved."), ("n_norm_out_of_range", INT64, "Converted values outside the channel's physical range (NORM_RANGES), set NULL in the _norm column; the _raw value is kept.")])
_CURVE_DOC = "Full-fidelity non-null curve values as published. Very large; loaded last."
T("VOLVE", "WITSML_CURVE_VALUE_TIME", "One row per log, time index and mnemonic with a non-null value.", _CURVE_DOC, [*_LOGK, ("index_time_utc", TS, "Index time, UTC."), ("mnemonic", S, "Mnemonic."), ("value", F, "Numeric value in the curve's source unit."), ("value_text", S, "Value when non-numeric.")], load_default=False)
T("VOLVE", "WITSML_CURVE_VALUE_DEPTH", "One row per log, depth index and mnemonic with a non-null value.", _CURVE_DOC, [*_LOGK, ("index_depth", F, "Index depth in the log's index_uom."), ("mnemonic", S, "Mnemonic."), ("value", F, "Numeric value in the curve's source unit."), ("value_text", S, "Value when non-numeric.")], load_default=False)

# Canonical drilling channels: selection order is per log, first mnemonic present wins.
CHANNELS = {
    "hole_depth": ("m", ["Depth", "DMEA", "MDEPTH"]),
    "bit_depth": ("m", ["BITDEP", "DBTM", "GS_DBTM"]),
    "block_position": ("m", ["BLOCKCOMP", "BPOS", "GS_BPOS"]),
    "hookload": ("kN", ["HKLD_AVG", "HKLD", "GS_HKLD"]),
    "wob": ("kN", ["WOB_AVG", "SWOB", "GS_SWOB"]),
    "torque": ("kN.m", ["TORQUE_AVG", "TQA"]),
    "surface_rpm": ("rpm", ["SURF_RPM", "RPM", "GS_RPM"]),
    "standpipe_pressure": ("kPa", ["PUMP", "SPPA", "GS_SPPA"]),
    "flow_in": ("L/min", ["FLOWIN", "TFLO", "GS_TFLO"]),
    "rop": ("m/h", ["ROP_AVG", "ROP", "GS_ROP"]),
    "mud_density_in": ("g/cm3", ["MWIN", "MWTI", "GS_MWTI"]),
    "mud_density_out": ("g/cm3", ["MWOUT", "MDOA", "GS_MDOA"]),
}
CORE_CHANNELS = {"hookload", "wob", "torque", "surface_rpm", "standpipe_pressure", "flow_in", "rop"}
UNIT_FACTORS = {  # (source unit, target unit) -> (factor, status)
    ("m", "m"): (1.0, "identity"), ("N", "kN"): (0.001, "converted"), ("kN", "kN"): (1.0, "identity"), ("kkgf", "kN"): (9.80665, "converted"),
    ("t", "kN"): (9.80665, "converted_assumed"), ("tonne", "kN"): (9.80665, "converted_assumed"), ("N.m", "kN.m"): (0.001, "converted"), ("kN.m", "kN.m"): (1.0, "identity"),
    ("c/s", "rpm"): (60.0, "converted"), ("rpm", "rpm"): (1.0, "identity"), ("RPM", "rpm"): (1.0, "identity"), ("Pa", "kPa"): (0.001, "converted"), ("kPa", "kPa"): (1.0, "identity"), ("bar", "kPa"): (100.0, "converted"),
    ("m3/s", "L/min"): (60000.0, "converted"), ("L/min", "L/min"): (1.0, "identity"), ("m3/min", "L/min"): (1000.0, "converted"), ("m/s", "m/h"): (3600.0, "converted"), ("m/h", "m/h"): (1.0, "identity"), ("kg/m3", "g/cm3"): (0.001, "converted"), ("g/cm3", "g/cm3"): (1.0, "identity"),
}
# Physically possible range of each channel in its normalized unit. These are generous rig limits, not
# typical values: a converted value outside them is an overflow, a missing-value marker (mud density 0)
# or a unit label that does not match the numbers (mud density near 12 labelled g/cm3). Such values are
# NULL in *_norm; *_raw keeps them. Small negative offsets (WOB, SPP) are real sensor behaviour and stay.
NORM_RANGES = {"hole_depth": (0, 10000), "bit_depth": (-100, 10000), "block_position": (-20, 100), "hookload": (-1000, 10000), "wob": (-1000, 2000), "torque": (-100, 200),
               "surface_rpm": (-50, 400), "standpipe_pressure": (-1000, 70000), "flow_in": (-500, 10000), "rop": (-50, 500), "mud_density_in": (0.5, 3.0), "mud_density_out": (0.5, 3.0)}


def _channel_cols():
    out = []
    for ch, (unit, _prefs) in CHANNELS.items():
        lo, hi = NORM_RANGES[ch]
        out += [(f"{ch}_norm", F, f"{ch} in {unit}; NULL when the source unit is missing or unrecognized, or the converted value is outside the physical range {lo} to {hi} {unit}."),
                (f"{ch}_raw", F, f"{ch} as recorded in the source unit."),
                (f"{ch}_raw_unit", S, "Source unit as declared.")]
    return out


_DRILL_DOC = "Canonical drilling channels with raw and normalized values. Grain is per log: overlapping logs on one wellbore are not deduplicated here. Rows carrying the same well and time from another log are separate observations. The gold drilling facts choose one log per wellbore and day."
_DK = [*_LOGK, ("uid_wellbore", S, "uidWellbore."), ("wellbore_norm", S, "Normalized NPD wellbore name."), ("log_name", S, "Log name."), ("service_company", S, "serviceCompany.")]
T("VOLVE", "WITSML_DRILLING_TIME", "One row per log file part and time index. Consecutive parts of one log can repeat an index.", _DRILL_DOC, [*_DK, ("index_time_utc", TS, "Index time, UTC."), *_channel_cols()])
T("VOLVE", "WITSML_DRILLING_DEPTH", "One row per log file part and depth index. Consecutive parts of one log can repeat an index.", _DRILL_DOC, [*_DK, ("index_depth", F, "Index depth."), ("index_uom", S, "Index depth unit."), *_channel_cols()])

# ---------------------------------------------------------------- RIG OPERATIONS
RIG_COLUMNS = {
    "total depth (ft)": ("total_depth_ft", "Total depth, ft."), "bit depth (ft)": ("bit_depth_ft", "Bit depth, ft."), "rop on depth step (ft/h)": ("rop_depth_step_ft_h", "ROP on depth step, ft/h."), "instantaneous rop (ft/h)": ("rop_instant_ft_h", "Instantaneous ROP, ft/h."),
    "hook height (ft)": ("hook_height_ft", "Hook height, ft."), "weight on hook (lbm)": ("weight_on_hook_lbm", "Weight on hook, lbm as labeled."), "weight on bit driller (lbm)": ("wob_driller_lbm", "Weight on bit (driller), lbm as labeled."),
    "top drive torque (lbf.ft)": ("top_drive_torque_lbf_ft", "Top drive torque, lbf.ft."), "top drive speed (1/min)": ("top_drive_speed_rpm", "Top drive speed, 1/min."), "stand pipe pressure (psi)": ("standpipe_pressure_psi", "Standpipe pressure, psi."), "pump speed 1 (1/min)": ("pump1_speed_per_min", "Pump 1 speed, 1/min."), "pump speed 2 (1/min)": ("pump2_speed_per_min", "Pump 2 speed, 1/min."),
    "flow pumps (gpm)": ("flow_pumps_gpm", "Pump flow, gpm."), "mud density cement unit (ppg)": ("mud_density_cement_unit_ppg", "Mud density at the cement unit, ppg."), "cement unit pressure (psi)": ("cement_unit_pressure_psi", "Cement unit pressure, psi."), "cement unit flow pump (gpm)": ("cement_unit_flow_gpm", "Cement unit flow, gpm."), "cement unit pit cumulated volume (bbl)": ("cement_unit_pit_cum_volume_bbl", "Cement unit cumulative pit volume, bbl."),
    "wireline hook depth (ft)": ("wireline_hook_depth_ft", "Wireline hook depth, ft."), "wireline speed and direction (ft/h)": ("wireline_speed_ft_h", "Wireline speed and direction, ft/h."), "wireline tension (lbm)": ("wireline_tension_lbm", "Wireline tension, lbm as labeled."),
    "stroke bottom down (euc)": ("stroke_bottom_down_euc", "Stroke bottom down, in engineering units as labeled; only in the 2023-08-27 workbook."),
}
T("RIG_OPERATIONS", "RIG_TELEMETRY", "One row per second per hole as published.", "UT-GOM2-2 rig telemetry from scientific methane-hydrate coring at Walker Ridge 313. An operational analog, not shale drilling, and not a private operator data. Time zone is unresolved.", [
    ("expedition", S, "UT-GOM2-2."), ("site", S, "Walker Ridge 313."), ("hole", S, "H002 or H003, from the file name."), ("report_day", D, "Folder date, the publisher's daily grouping."), ("ts_local", TS, "Date and Time as recorded; the time zone is not stated."), ("ts_raw", S, "Timestamp cells as recorded."),
    *[(c, F, d) for c, d in RIG_COLUMNS.values()], ("source_kind", S, "data_original, data_draft, or plots_copy_fallback."), *_SHEET])
T("RIG_OPERATIONS", "WORKBOOK_COMPARISON", "One row per compared companion file and original.", "Value-level comparison of Plots workbook copies and TXT exports with the Data workbooks.", [
    ("report_day", D, "Folder date."), ("original_rel_path", S, "Data workbook."), ("companion_rel_path", S, "Compared file."), ("companion_kind", S, "plots_copy or txt_export."), ("n_rows_original", INT64, "Timestamped rows in the original."), ("n_rows_companion", INT64, "Timestamped rows in the companion."), ("n_common_timestamps", INT64, "Timestamps in both."), ("n_cells_compared", INT64, "Cells compared on common timestamps and columns."), ("n_cells_different", INT64, "Cells differing beyond tolerance."), ("columns_only_in_companion", S, "Columns found only in the companion."), ("columns_with_differences", S, "Columns with differing values."), ("verdict", S, "same_values, values_differ, partial_overlap, or original_unreadable.")])

# ---------------------------------------------------------------- NLOG
_UNS = " " + UNRESOLVED
NLOG_SPECS = {
    "nlog_dirstelsel": ("DIRECTIONAL_SURVEY", "One row per survey station in the published CSV.", [("NITG_NR", "s"), ("UWI", "s"), ("WELLBORE", "s"), ("STELSEL", "s"), ("DATA_SOURCE", "s"), ("AH_DEPTH", "n"), ("TV_DEPTH_NAP", "n"), ("AZIMUTH", "n"), ("DEV_ANGLE", "n"), ("COORD_SYSTEM_CD", "s"), ("REMARK", "s"), ("X_SURFACE_UTM31_ED50", "n"), ("Y_SURFACE_UTM31_ED50", "n"), ("DX_UTM31_ED50", "n"), ("DY_UTM31_ED50", "n"), ("X_SURFACE_RD", "n"), ("Y_SURFACE_RD", "n"), ("DX_RD", "n"), ("DY_RD", "n"), ("X_SURFACE_UTM31_WGS84", "n"), ("Y_SURFACE_UTM31_WGS84", "n"), ("DX_UTM31_WGS84", "n"), ("DY_UTM31_WGS84", "n"), ("LAST_UPDATED", "d")]),
    "nlog_stratstelsel": ("STRATIGRAPHY", "One row per stratigraphic interval.", [("NITG_NR", "s"), ("UWI", "s"), ("WELLBORE", "s"), ("STELSEL", "s"), ("DATA_SOURCE", "s"), ("TOP_AH", "n"), ("BOTTOM_AH", "n"), ("TV_TOP_NAP", "n"), ("TV_BOTTOM_NAP", "n"), ("TV_THICKNESS", "n"), ("STRAT_UNIT_CD", "s"), ("STRAT_UNIT_NM", "s"), ("ANOMALY_CD", "s"), ("X_TOP_UTM31_ED50", "n"), ("Y_TOP_UTM31_ED50", "n"), ("X_BOTTOM_UTM31_ED50", "n"), ("Y_BOTTOM_UTM31_ED50", "n"), ("X_TOP_RD", "n"), ("Y_TOP_RD", "n"), ("X_BOTTOM_RD", "n"), ("Y_BOTTOM_RD", "n"), ("X_TOP_UTM31_WGS84", "n"), ("Y_TOP_UTM31_WGS84", "n"), ("X_BOTTOM_UTM31_WGS84", "n"), ("Y_BOTTOM_UTM31_WGS84", "n"), ("STRAT_SOURCE_CD", "s"), ("LAST_UPDATED", "d")]),
    "nlog_poroperm": ("POROPERM", "One row per core plug measurement as published.", [("NITG_NR", "s"), ("UWI", "s"), ("SHORT_NM", "s"), ("DEPTH", "n"), ("POROSITY", "n"), ("HOR_PERMEABILITY", "n"), ("GRAIN_DENSITY", "n"), ("VERT_PERMEABILITY", "n"), ("FORMATION_FACTOR", "n"), ("ANALYSIS_NR", "s"), ("CORE_NR", "s"), ("LAB", "s"), ("LAB_NR", "s"), ("LAB_REPORT_DATE", "d"), ("REMARK", "s"), ("TOP_STRAT", "n"), ("BOTTOM_STRAT", "n"), ("STRAT_UNIT_CD", "s"), ("STRAT_UNIT_NM", "s")]),
}
for _k, (_name, _grain, _spec) in NLOG_SPECS.items():
    _cols = []
    for _c, _kind in _spec:
        _l = _c.lower()
        if _kind == "d":
            _cols += [(_l + "_raw", S, f"{_c} as written."), (_l, D, f"{_c} parsed as dd-mm-yy; a two-digit year that would fall after the file's publication date is read as the previous century.")]
        elif _kind == "n":
            _cols.append((_l, F, f"{_c}; decimal comma converted to a point." + _UNS))
        else:
            _cols.append((_l, S, f"{_c} as written."))
            if _c == "LAB":
                _cols.append(("lab_key", S, "LAB upper-cased with everything but A-Z and 0-9 removed, so case and punctuation variants group together. Different names (abbreviations, branch names) are not merged."))
    T("NLOG", _name, _grain, "NLOG borehole data. The published files do not identify well purpose, so petroleum and geothermal wells cannot be separated here.", _cols + SRC_REC)
T("NLOG", "LAB_MEASUREMENT", "One row per published measured value.", "Rock-Eval and vitrinite reflectance results; these two files share a layout.", [
    ("measurement_kind", S, "rock_eval or vitrinite."), ("sample_nr", S, "SAMPLE_NR."), ("nitg_nr", S, "NITG_NR."), ("uwi", S, "UWI."), ("short_nm", S, "SHORT_NM."), ("top_depth", F, "TOP_DEPTH." + _UNS), ("bottom_depth", F, "BOTTOM_DEPTH." + _UNS), ("sample_type_nm", S, "SAMPLE_TYPE_NM."), ("measurement_nr", S, "MEASUREMENT_NR."), ("measured_value_nr", S, "MEASURED_VALUE_NR."),
    ("parameter_and_unit", S, "PARAMETER_AND_UNIT as written."), ("parameter", S, "Parameter text with the unit removed."), ("unit_parsed", S, "Unit parsed from PARAMETER_AND_UNIT."), ("value_raw", S, "VALUE as written."), ("value", F, "Parsed value."), ("exec_organisation", S, "EXEC_ORGANISATION."), ("measurement_date_raw", S, "MEASUREMENT_DATE as written."), ("quality_label", S, "QUALITY_LABEL."), ("remark", S, "REMARK."), ("prescription", S, "PRESCRIPTION."), ("apparatus_nm", S, "APPARATUS_NM."), *SRC_REC])
T("NLOG", "GAS_COMPOSITION_SAMPLE", "One row per gas sample record.", "Gas composition sample headers.", [
    ("sample_nr", S, "SAMPLE_NR."), ("analysis_type", S, "ANALYSIS_TYPE."), ("uwi", S, "UWI."), ("short_nm", S, "SHORT_NM."), ("formation", S, "FORMATION."), ("upper_depth", F, "UPPER_DEPTH." + _UNS), ("lower_depth", F, "LOWER_DEPTH." + _UNS), ("sample_type", S, "SAMPLE_TYPE."), ("owner", S, "OWNER."), ("laboratory", S, "LABORATORY."), ("sampling_date_raw", S, "SAMPLING_DATE as written."), ("sampling_date", D, "SAMPLING_DATE parsed as dd-mm-yy; a two-digit year that would fall after the file's publication date is read as the previous century."), ("analysis_date_raw", S, "ANALYSIS_DATE as written."), ("analysis_date", D, "ANALYSIS_DATE parsed as dd-mm-yy, same century rule."), ("gas_comp_type", S, "GAS_COMP_TYPE."), ("remarks", S, "REMARKS."), *SRC_REC])
T("NLOG", "GAS_COMPOSITION_VALUE", "One row per sample and non-null component column.", "Gas components, unpivoted. One column holds several kinds of value; filter on component_kind before summing. A column name ending in # is a separate published column and is kept verbatim; its meaning is not documented in the download.", [
    ("sample_nr", S, "SAMPLE_NR."), ("component", S, "Column name as written."),
    ("component_kind", S, "From the column name: species (one compound, or one co-eluting peak such as BENZENE_CYCLOHEXANE), group_total (a carbon-number group, plus fraction, NON_N_, TOTAL_ or OTHER_COMPONENTS value that can overlap the species), isotope (DELTA_ ratios), gas_property (density, specific gravity, heating values), or undocumented (# columns). Only species rows are candidates for a composition sum."),
    ("value", F, "Value." + _UNS), ("value_raw", S, "Value as written."), *SRC_REC])

# ---------------------------------------------------------------- HFTS2
_WELLID = [("well_id", S, "HFTS-2 well label from the folder, such as B2H."), ("api_number", S, "API number when stated in the file."), *SRC]
T("HFTS2", "LAS_FILE", "One row per LAS file.", "LAS headers.", [
    ("las_file_id", S, "Hash of source_rel_path."), ("file_name", S, "File name."), ("las_version", S, "VERS."), ("wrap", S, "WRAP."), ("delimiter", S, "DLM, defaulting to SPACE."), ("null_value", S, "NULL as written."), ("well_name", S, "WELL."), ("company", S, "COMP."), ("service_company", S, "SRVC."), ("log_date", S, "DATE as written."), ("start_index", F, "STRT."), ("stop_index", F, "STOP."), ("step", F, "STEP."), ("index_unit", S, "Unit of STRT."), ("index_mnemonic", S, "First curve."), ("n_curves", INT64, "Curves defined."), ("n_rows", INT64, "Data rows parsed."), ("n_rows_rejected", INT64, "Rows quarantined."), ("is_revised", B, "File name contains REVISED."), *_WELLID])
T("HFTS2", "LAS_CURVE", "One row per curve per LAS file.", "LAS curve definitions.", [("las_file_id", S, "Joins HFTS2.LAS_FILE."), ("position", INT64, "Column position."), ("mnemonic", S, "Mnemonic."), ("unit", S, "Unit as written."), ("api_code", S, "Value field."), ("description", S, "Description."), ("n_values", INT64, "Non-null values."), ("n_text_values", INT64, "Non-numeric values."), ("value_min", F, "Minimum."), ("value_max", F, "Maximum.")])
T("HFTS2", "LAS_PARAMETER", "One row per header parameter per LAS file.", "LAS well and parameter sections.", [("las_file_id", S, "Joins HFTS2.LAS_FILE."), ("section", S, "Section name."), ("mnemonic", S, "Mnemonic."), ("unit", S, "Unit."), ("param_value", S, "Value."), ("description", S, "Description.")])
T("HFTS2", "LAS_VALUE", "One row per LAS file, index and curve with a non-null value.", "LAS values in the curve's source unit.", [("las_file_id", S, "Joins HFTS2.LAS_FILE."), ("data_section", S, "Data section."), ("record_no", INT64, "1-based data record."), ("index_value", F, "Value of the first curve."), ("mnemonic", S, "Curve."), ("value", F, "Numeric value."), ("value_text", S, "Non-numeric value.")])
T("HFTS2", "SURVEY_STATION", "One row per station per survey workbook.", "Directional surveys from layouts that differ by vendor; columns map from each workbook's own header.", [("survey_source", S, "File name."), ("sheet_name", S, "Worksheet."), ("header_row", INT64, "Detected header row."), ("source_row", INT64, "1-based sheet row."), ("md", F, "Measured depth."), ("md_unit", S, "Unit from the header or units row, when present."), ("inclination_deg", F, "Inclination."), ("azimuth_deg", F, "Azimuth."), ("tvd", F, "True vertical depth."), ("tvd_unit", S, "Unit from the header or units row, when present."), *_WELLID])
T("HFTS2", "FRACTURE_MAP", "One row per stage and published fracture-map workbook.", "OptaSense fracture-map tables. They contain stage timing, perforation depth, cluster counts and interpreted fracture positions. They do not contain pressure, rate or proppant.", [("monitored_well", S, "Well column."), ("stage", INT64, "Stage number."), ("stage_start_utc", TS, "Stage Start (UTC)."), ("top_perf", F, "TopPerf; unit not declared, the depth range is consistent with feet."), ("bottom_perf", F, "BottomPerf; unit not declared."), ("frac_1", F, "Frac 1 position as published."), ("frac_2", F, "Frac 2 position as published."), ("frac_3", F, "Frac 3 position as published."), ("cluster_count", INT64, "Cluster #."), ("perf_count", INT64, "Perf #."), ("other_columns_json", S, "Any other published columns as JSON."), ("source_row", INT64, "1-based sheet row."), *SRC])
T("HFTS2", "ROCK_PROPERTY", "One row per depth sample per well.", "Derived rock-property and brittleness outputs from a third-party analysis script, as published. These are calculated products, not direct measurements.", [("well_id", S, "Well label."), ("depth_md_ft", F, "Measured depth, ft."), ("tvd_ft", F, "TVD, ft."), ("inc_deg", F, "Inclination, degrees."), ("orient", F, "ORIENT as published."), ("rhob_gcc", F, "Bulk density, g/cc."), ("dtc_usft", F, "Compressional slowness, us/ft."), ("dts_usft", F, "Shear slowness, us/ft."), ("vp_ms", F, "Vp, m/s."), ("vs_ms", F, "Vs, m/s."), ("pr_dyn", F, "Dynamic Poisson ratio."), ("e_gpa", F, "Young's modulus, GPa."), ("e_mpsi", F, "Young's modulus, Mpsi."), ("bi_e_pct", F, "Brittleness from E, percent."), ("bi_pr_pct", F, "Brittleness from Poisson ratio, percent."), ("bi_pct", F, "Combined brittleness, percent."), *SRC_REC])
T("HFTS2", "FIBER_FILE", "One row per HDF5 file.", "Low-frequency DAS file metadata.", [("file_id", S, "Hash of source_rel_path."), ("fiber_well", S, "Well carrying the fiber, from the folder."), ("treatment_well", S, "Well in parentheses in the folder name; its role is inferred from naming only."), ("acquisition_id", S, "AcquisitionId."), ("measurement_start_utc", TS, "MeasurementStartTime."), ("part_start_utc", TS, "PartStartTime."), ("part_end_utc", TS, "PartEndTime."), ("n_loci", INT64, "Locus dimension."), ("n_times", INT64, "Time dimension."), ("gauge_length_m", F, "Gauge length, m."), ("spatial_sampling_m", F, "Spatial sampling interval, m."), ("output_data_rate_hz", F, "OutputDataRate."), ("raw_data_unit", S, "RawDataUnit as written."), ("dimensions", S, "RawData Dimensions attribute."), ("pulse_rate_hz", F, "PulseRate."), ("min_frequency_hz", F, "MinimumFrequency."), ("max_frequency_hz", F, "MaximumFrequency."), ("depth_mapping_available", B, "TRUE when a calibrated channel depth table exists for this fiber."), *SRC])
T("HFTS2", "FIBER_CHANNEL_DEPTH", "One row per DAS channel in the published depth table.", "Calibrated channel depth table, published for the B1H fiber.", [("fiber_well", S, "Fiber well."), ("channel", INT64, "DAS channel."), ("depth_m_kb", F, "Calibrated depth, m below kelly bushing; negative values lie above datum."), *SRC])
T("HFTS2", "FIBER_PHASE_SAMPLE", "One row per file, time step and locus.", "Low-frequency DAS phase samples. phase_rad is raw_count/10430.4 from RawDataUnit. No strain or strain-rate conversion is claimed.", [("file_id", S, "Joins HFTS2.FIBER_FILE."), ("fiber_well", S, "Fiber well."), ("sample_time_utc", TS, "RawDataTime."), ("locus", INT64, "Locus index."), ("raw_count", INT64, "RawData integer."), ("phase_rad", F, "raw_count / 10430.4."), ("depth_m_kb", F, "From HFTS2.FIBER_CHANNEL_DEPTH when available; NULL when the depth mapping is unresolved.")])

# ---------------------------------------------------------------- DOCUMENTS
T("DOCUMENTS", "SOURCE_ATTRIBUTION", "One row per source dataset.", "Publisher, license and caution text carried with every document and table.", [("source_dataset", S, "Dataset key."), ("title", S, "Dataset title."), ("publisher", S, "Publisher or data owner."), ("landing_url", S, "Source page."), ("license_note", S, "License or terms as found."), ("operational_context", S, "What the data is and is not."), ("public_source_only", B, "TRUE for every dataset: none is a private operator operational data.")])
T("DOCUMENTS", "DOCUMENT", "One row per text-bearing source document.", "Document catalog with verified links.", [("doc_id", S, "Hash of rel_path."), ("source_dataset", S, "Joins DOCUMENTS.SOURCE_ATTRIBUTION."), ("rel_path", S, "Path relative to OilGasDemo."), ("file_name", S, "File name."), ("doc_type", S, "pdf, html, text, or workbook."), ("title", S, "Title from metadata or first line."), ("title_source", S, "How the title was found."), ("report_date", D, "Date stated in the file name, when any."), ("n_locations", INT64, "Pages, sections or sheets."), ("n_locations_with_text", INT64, "Locations with text."), ("n_locations_need_ocr", INT64, "Image-only pages."), ("extraction_status", S, "ok, partial, needs_ocr, empty, or failed."), ("extraction_issue", S, "Issue text."), ("preferred_for_retrieval", B, "FALSE for a representation with a preferred twin."), ("twin_rel_path", S, "Other representation of the same report."), ("ddr_report_id", S, "Validated VOLVE.DDR_REPORT key."), ("wellbore_norm", S, "Volve wellbore from the folder name."), ("hfts_well_id", S, "HFTS-2 well from the path."), ("rig_hole", S, "UT-GOM2-2 hole from the file name."), ("sha256", S, "File hash.")])
T("DOCUMENTS", "DOCUMENT_TEXT", "One row per chunk of a page, section or sheet.", "Retrieval text. Chunks stay within one location, so citations are exact.", [("doc_id", S, "Joins DOCUMENT."), ("source_dataset", S, "Dataset key."), ("rel_path", S, "Path."), ("location_type", S, "page, section, lines, or sheet."), ("page_number", INT64, "1-based PDF page."), ("location", S, "Stable location label."), ("chunk_index", INT64, "0-based chunk within the location."), ("chunk_text", S, "Text."), ("n_chars", INT64, "Characters."), ("extraction_method", S, "Extractor."), ("extraction_issue", S, "Issue."), ("preferred_for_retrieval", B, "Copy of the document flag.")])

PARSER_VERSIONS = {"fracfocus": "2", "volve_production": "1", "ddr": "4", "witsml_meta": "3", "witsml_logs": "3", "rig_telemetry": "2", "rig_compare": "1", "nlog": "3", "nlog_compare": "2", "las": "3", "hfts_survey": "2", "frac_map": "1", "rock_props": "2", "fiber_meta": "1", "fiber_samples": "1", "documents": "2", "attribution": "1"}
