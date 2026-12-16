"""Personal lab only. Metadata identity check before any write. No saved credentials."""

from pathlib import Path
import hashlib
import json
import os
import re
import time
from threading import Lock
from contextlib import contextmanager
import snowflake.connector as sf

_journal_lock = Lock()
HERE = Path(__file__).resolve().parents[1]
OUT = HERE / "reports" / "runtime"
ROLES = (
    "DEV_AUTHOR",
    "DEV_CI",
    "PROD_DEPLOY",
    "PROD_PROMOTE",
    "RELEASE_OWNER",
    "VALIDATOR",
    "PROD_CONSUMER",
    "STRUCTURED_ONLY",
    "DOCS_ONLY",
    "DATA_LOADER",
    "SECURITY_ADMIN",
    "DEV_VALIDATOR",
    "GIT_SYNC",
    "DEV_COMPARE",
    "COST_READER",
)
SERVICES = (
    "DEV_CI",
    "PROD_DEPLOY",
    "VALIDATOR",
    "PROD_CONSUMER",
    "STRUCTURED_ONLY",
    "DOCS_ONLY",
    "DEV_VALIDATOR",
    "GIT_SYNC",
    "DEV_COMPARE",
)


def records(cur):
    keys = [d[0].lower() for d in cur.description]
    return [dict(zip(keys, row)) for row in cur.fetchall()]


class Run:
    def __init__(self, con):
        self.con = con
        self.cur = con.cursor()
        self.role = "ACCOUNTADMIN"
        self.user = None
        self.deadline = None
        OUT.mkdir(parents=True, exist_ok=True)

    def sql(self, sql, label=None, params=None):
        start = time.monotonic()
        if self.deadline is not None and start >= self.deadline:
            raise TimeoutError("warehouse window closed")
        status = "FAILED"
        try:
            # The connector submits a server cancellation when its timer expires.
            # Only a server error or a history event can confirm cancellation.
            if self.deadline is None:
                result = self.cur.execute(sql, params)
            else:
                result = self.cur.execute(
                    sql, params, timeout=max(1, int(self.deadline - start))
                )
            status = "OK"
            return result
        except sf.Error as exc:
            status = str(exc.errno)
            raise
        finally:
            summary = dict(
                query_id=self.cur.sfqid,
                role=self.role,
                step=label or sql.split()[0],
                digest=hashlib.sha256(sql.encode()).hexdigest(),
                code=status,
                seconds=round(time.monotonic() - start, 3),
            )
            # Preserve the original trial journal. Separate concurrent processes and serialize threads.
            with (
                _journal_lock,
                (OUT / f"queries-{os.getpid()}.jsonl").open("a", encoding="utf8") as f,
            ):
                f.write(json.dumps(summary) + "\n")

    def rows(self, sql, label=None):
        return records(self.sql(sql, label))

    def switch(self, role):
        if role not in ("ACCOUNTADMIN", "ORGADMIN") and role not in ROLES:
            raise ValueError("role")
        full = (
            role if role.endswith("ADMIN") and role not in ROLES else "OILGAS_" + role
        )
        self.sql("USE ROLE " + full)
        self.role = full
        self.sql("USE SECONDARY ROLES NONE")
        if self.sql("SELECT CURRENT_ROLE()").fetchone()[0] != full:
            raise PermissionError("wrong active role")

    def identity(self, restored_snapshot=None):
        self.sql("USE SECONDARY ROLES NONE")
        org, ac, loc, region, role, usr = self.sql(
            "select current_organization_name(),current_account_name(),current_account(),current_region(),current_role(),current_user()"
        ).fetchone()
        key = hashlib.sha256((org + ac + loc).encode()).hexdigest()[:16]
        if (
            os.environ.get("OILGAS_ACCOUNT_FINGERPRINT") != key
            or region != "AWS_US_EAST_2"
            or role != "ACCOUNTADMIN"
            or os.environ["SNOWFLAKE_ACCOUNT"].upper() not in (org + "-" + ac, loc)
        ):
            raise PermissionError("account guard")
        users = self.rows("SHOW USERS")
        if not any(
            u["name"] == usr
            and str(u["login_name"]).casefold()
            == os.environ["SNOWFLAKE_USER"].casefold()
            for u in users
        ):
            raise PermissionError("unexpected principal")
        self.user = '"' + usr.replace('"', '""') + '"'
        if restored_snapshot is not None:
            from ops.preflight import restored_bronze

            restored_bronze(self, restored_snapshot)
            return self
        for env in ["DEV", "PROD"]:
            tables = {
                r["name"]: r["rows"]
                for r in self.rows(f"show tables in schema OILGAS_GOLD_{env}.MART")
            }
            if (
                len(tables) != 24
                or tables.get("DIM_DOCUMENT") != 3683
                or tables.get("FCT_FRAC_JOB") != 252183
            ):
                raise PermissionError("unexpected project inventory")
        return self


@contextmanager
def session(*, restored_snapshot=None):
    con = sf.connect(
        connection_name="oilgas_demo",
        role="ACCOUNTADMIN",
        enable_server_session_keep_alive_auto_detection=False,
        login_timeout=20,
        network_timeout=60,
        session_parameters={
            "QUERY_TAG": "OILGAS_V3_TRIAL",
            "STATEMENT_TIMEOUT_IN_SECONDS": 90,
            "STATEMENT_QUEUED_TIMEOUT_IN_SECONDS": 10,
        },
    )
    try:
        yield Run(con).identity(restored_snapshot)
    finally:
        con.close()


def script(r, path, **attrs):
    from ai.ci.semantic import JINJA
    from snowflake.connector.util_text import split_statements
    from io import StringIO

    text = JINJA.from_string((HERE / path).read_text(encoding="utf8")).render(**attrs)
    for sql, _ in split_statements(StringIO(text), remove_comments=True):
        if sql.strip().strip(";"):
            r.sql(sql, Path(path).name)


def safe_message(exc):
    msg = re.sub(r"(?i)\S+@[^\s]+|[\w-]{50,}", "***", getattr(exc, "msg", ""))
    return (getattr(exc, "errno", 0), msg[:300])
