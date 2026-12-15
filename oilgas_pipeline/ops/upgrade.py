"""Install the route migration in an initialized but empty project control schema."""

from io import StringIO
from snowflake.connector.util_text import split_statements
from ai.release.snapshot import digest
from ops.session import HERE, sf

P = "OILGAS_OPS.CONTROL_PLANE."


def install(r):
    if r.role != "OILGAS_RELEASE_OWNER":
        raise PermissionError("owner")
    if r.sql(
        "select release_id,pending_op from "
        + P
        + "ACTIVE_RELEASE where environment='PROD'"
    ).fetchall() != [(None, None)]:
        raise PermissionError("active route")
    for table in (
        "SEALED_RELEASE_MANIFEST",
        "VALIDATION_ATTESTATION",
        "RELEASE_OPERATIONS",
        "ROUTE_SMOKE",
    ):
        if r.sql("select count(*) from " + P + table).fetchone()[0]:
            raise PermissionError("existing release state")
    cols = {
        "RELEASE_OPERATIONS": "REQUEST_DIGEST",
        "VALIDATION_ATTESTATION": "OBSERVED_DEFINITION",
    }
    evidence = {}
    text = (HERE / "ops/route.sql").read_text()
    for statement, _ in split_statements(StringIO(text), remove_comments=True):
        sql = statement.strip()
        if not sql:
            continue
        if sql.startswith("ALTER TABLE"):
            table = sql.split()[2].split(".")[-1]
            if cols[table] in {
                row["name"] for row in r.rows("desc table " + P + table)
            }:
                continue
        elif sql.startswith("CREATE TABLE"):
            sql = sql.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)
        elif sql.startswith("CREATE SECURE VIEW"):
            sql = sql.replace(
                "CREATE SECURE VIEW", "CREATE OR REPLACE SECURE VIEW", 1
            ).replace(" AS\n", " COPY GRANTS AS\n", 1)
        elif sql.startswith("CREATE PROCEDURE"):
            sql = sql.replace(
                "CREATE PROCEDURE", "CREATE OR REPLACE PROCEDURE", 1
            ).replace(
                "returns varchar language sql",
                "copy grants returns varchar language sql",
                1,
            )
        else:
            raise ValueError("unexpected migration")
        r.sql(sql, "protected route migration")
        evidence[digest(sql)] = r.cur.sfqid
    return evidence


def verify_denials(run):
    if run.role != "OILGAS_PROD_PROMOTE":
        raise PermissionError("separation")
    results = {}
    for rid, phase in (
        ("R0001", "PREPARE"),
        ("R0001", "ROLLBACK"),
        ("R0002", "PREPARE"),
        ("R0002", "COMMIT"),
    ):
        op = "DENIAL_" + rid + "_" + phase
        try:
            run.sql(
                "call " + P + "MOVE_ROUTE(%s,null,%s,%s,%s)",
                params=(op, rid, "0" * 64, phase),
            )
        except sf.Error as ex:
            if "Route gate rejected" not in ex.msg:
                raise
            results[op] = run.cur.sfqid
        else:
            raise PermissionError("accepted missing proof")
    return results
