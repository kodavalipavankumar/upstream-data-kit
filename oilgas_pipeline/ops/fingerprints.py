"""Order-independent Snowflake fingerprints for materialized release tables."""

import re
from ai.release.snapshot import digest


def table_identity(run, table):
    if (
        run.role not in {"OILGAS_RELEASE_OWNER", "OILGAS_VALIDATOR"}
        or not re.fullmatch(
            r"OILGAS_GOLD_PROD\.(?:KNOWLEDGE|MART)_R[0-9]{4,10}\.[A-Z0-9_]+", table
        )
        or "_R0001." in table
    ):
        raise PermissionError("release table")
    columns = run.rows("describe table " + table)
    schema = [
        (c["name"], c["type"], c["null?"]) for c in columns if c["kind"] == "COLUMN"
    ]
    if not schema or any(not re.fullmatch("[A-Z0-9_]+", c[0]) for c in schema):
        raise ValueError("schema")
    # Fixed column order and SQL type. ARRAY_CONSTRUCT keeps SQL NULL in place.
    projection = ",".join('"' + c[0] + '"' for c in schema)
    sql = f"""with row_hash as (
       select sha2(to_json(array_construct({projection})),256) as h from {table}
    ), grouped as (
       select h,count(*) as n from row_hash group by h
    )
    select left(h,3) as bucket,sum(n) as row_count,
       sha2(listagg(h || ':' || n::varchar, ',') within group (order by h),256) as partition_hash
       from grouped group by left(h,3) order by bucket"""
    parts = run.sql(sql).fetchall()
    if not run.cur.sfqid or any(
        not re.fullmatch("[0-9a-f]{3}", p)
        or int(n) < 1
        or not re.fullmatch("[0-9a-f]{64}", h)
        for p, n, h in parts
    ):
        raise ValueError("invalid partition")
    return dict(
        table=table,
        schema=schema,
        algorithm="Snowflake ARRAY_CONSTRUCT JSON SHA256/prefix12/sorted multiplicities/v1",
        count=sum(int(n) for _, n, _ in parts),
        partitions=parts,
        identity=digest([table, schema, parts]),
        query=run.cur.sfqid,
    )


def prepare(run):
    for setting in (
        "timezone='UTC'",
        "use_cached_result=false",
        "timestamp_output_format='YYYY-MM-DD HH24:MI:SS.FF9 TZHTZM'",
        "date_output_format='YYYY-MM-DD'",
    ):
        run.sql("alter session set " + setting)
