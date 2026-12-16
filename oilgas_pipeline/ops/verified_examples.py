"""Independent fact-grain references for every registered semantic example."""

from ai.ci.full import verified_queries
from ai.ci.semantic import views
from ai.evals.evaluate import equivalent
from ai.evals.runtime import typed
from ai.release.snapshot import digest

# Dimensions first, then independently specified measures. Views are never queried
# while computing the local reference. Preserve nulls, duplicate grain and units.
EXAMPLES = {
    "SV01": ("wellbore_norm", "sum(oil_sm3)"),
    "SV01_2": (
        "wellbore_norm",
        "sum(oil_sm3),sum(water_sm3),sum(water_sm3)/nullif(sum(water_sm3)+sum(oil_sm3),0)",
    ),
    "SV01_3": ("wellbore_norm", "max(month_start_date) filter(where oil_sm3>0)"),
    "SV02": ("wellbore_norm", "sum(oil_vol) filter(where flow_kind='production')"),
    "SV03": (
        "report_id",
        "sum(duration_hours) filter(where activity_class='interruption')",
    ),
    "SV04": ("report_id", "max(reported_md) filter(where md_uom='m')"),
    "SV05a": ("report_id", "count(*)"),
    "SV05b": ("wellbore_norm", "sum(samples)"),
    "SV06": (
        "operator_name,job_year",
        "count(disclosure_id) filter(where date_quality='ok'),count(distinct well_key) filter(where date_quality='ok')",
    ),
    "SV07": (
        "w.hfts_well_id,f.ingredient_name",
        "count(f.ingredients_id) filter(where eligible),sum(f.mass_ingredient_lb) filter(where eligible)",
    ),
    "SV07_2": ("f.ingredient_name", "count(f.ingredients_id) filter(where eligible)"),
    "SV08": ("water_source_id", "count(water_source_id) filter(where eligible)"),
    "SV08_2": (
        "state_name",
        "count(water_source_id) filter(where eligible),count(*) filter(where eligible and lower(water_source) like '%produced%')::double/nullif(count(*) filter(where eligible),0)",
    ),
    "SV09": ("monitored_well", "avg(hours_since_previous_stage)"),
    "SV09_2": ("monitored_well", "count(*)"),
    "SV10": ("well_id", "count(bi_pct)"),
    "SV11": ("doc_id", "count(distinct doc_id)"),
    "SV12": (
        "well_key",
        "case when count(*)=1 then max(estimated_gal_per_mapped_stage) end",
    ),
    "SV13": ("hole", "sum(seconds_recorded)"),
    "SV14": ("uwi", "count(*)"),
    "SV15": ("formation", "count(*)"),
    "SV16a": ("dataset", "case when count(*)=1 then max(rows_flagged) end"),
    "SV16b": ("source_group", "sum(files)"),
}


def reference(t, key):
    base = key.split("_")[0]
    table = views(t)[base]["depends"][0].split(".")[-1]
    schema = "MART_" + t.release
    dims, metrics = EXAMPLES[key]
    sources = schema + "." + table + " f"
    having = ""
    if base == "SV07":
        sources += (
            f" left join {schema}.dim_supplier s on s.supplier_key=f.supplier_key"
        )
        metrics = metrics.replace(
            "eligible",
            "f.date_quality='ok' and f.ingredients_id is not null and s.is_placeholder=false",
        )
        if key == "SV07":
            sources += f" left join {schema}.dim_well w on w.well_key=f.well_key"
            having = (
                " having w.hfts_well_id is not null and " + metrics.split(",")[0] + ">0"
            )
    if base == "SV08":
        metrics = metrics.replace(
            "eligible", "date_quality='ok' and trim(water_source)<>''"
        )
    order = " order by 4 desc nulls last" if key == "SV01_2" else ""
    return f"select {dims},{metrics} from {sources} group by {dims}{having}{order}"


def compare(key, expected, actual):
    n = len(EXAMPLES[key][0].split(","))
    if not expected or not actual or len(expected) != len(actual):
        return False
    size = len(expected[0])
    if size <= n or any(len(r) != size for rows in (expected, actual) for r in rows):
        return False
    for i in range(n, size):

        def column(rows):
            return [tuple(typed(x) for x in (*r[:n], r[i])) for r in rows]

        if not equivalent(column(expected), column(actual)):
            return False
    if key == "SV01_2":
        values = [r[-1] for r in actual]
        if (
            sorted(values, key=lambda v: (v is None, -v if v is not None else 0))
            != values
        ):
            return False
    return True


def execute(run, t, local):
    role = "OILGAS_DEV_VALIDATOR" if t.env == "DEV" else "OILGAS_VALIDATOR"
    if run.role != role or run.sql(
        "select current_user(),current_role()"
    ).fetchone() != (role + "_SVC", role):
        raise PermissionError("validator required")
    examples = verified_queries(t)
    if examples.keys() != EXAMPLES.keys():
        raise ValueError("unregistered query")
    results = {}
    for key, sql in examples.items():
        expected = local.execute(reference(t, key)).fetchall()
        actual = run.sql(sql).fetchall()
        ok = compare(key, expected, actual)
        results[key] = dict(
            agrees=ok,
            query=run.cur.sfqid,
            definition=digest(sql),
            count=len(actual),
            local=digest(expected),
            observed=digest(actual),
        )
    return results
