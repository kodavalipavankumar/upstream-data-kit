"""Conservative, durable per-operation reservations for a single personal trial."""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import time
import re
import sqlite3

from ops.session import OUT

# Thousandths of a credit. Historical reservations stay immutable.
# A quiescent warehouse checkpoint can settle unused time against metered use.
CAPS = {"warehouse": 2000, "inference": 1600, "index": 200, "serverless": 200}
# Remaining 1 credit covers metering lag, storage and cloud services.


class Budget:
    def __init__(self, verified_available, expires, path=OUT / "allowance.sqlite"):
        if expires.tzinfo is None:
            raise ValueError("require absolute expiry")
        self.expires = expires
        self.limit = min(5000, int(Decimal(str(verified_available)) * 1000)) - 1000
        if self.limit <= 0:
            raise PermissionError("insufficient headroom")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute(
                "create table if not exists reservations (operation text primary key, category text, amount integer, recorded default current_timestamp)"
            )

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=2)
        try:
            with db:
                yield db
        finally:
            db.close()

    def exposure(self, db):
        totals = dict(
            db.execute(
                "select category,sum(amount) from reservations group by category"
            )
        )
        caps = CAPS
        db.execute(
            "create table if not exists metered_windows (cutoff integer primary key, original integer, estimate integer, evidence text)"
        )
        mark = db.execute("select original, estimate from metered_windows").fetchone()
        if mark:
            totals["warehouse"] -= mark[0] - mark[1]
            caps = {
                "warehouse": 1450,
                "inference": 2220,
                "index": 235,
                "serverless": 95,
            }
        return totals, caps

    def reconcile_idle(self, r):
        """One warehouse-only reconciliation. Never deduct unmetered AI or service costs."""
        if r.role != "ACCOUNTADMIN":
            raise PermissionError("monitor authority")
        with self.connection() as db:
            db.execute("begin immediate")
            totals, _ = self.exposure(db)
            if db.execute("select count(*) from metered_windows").fetchone()[0]:
                raise ValueError("trial windows already settled")
            if totals.get("warehouse") != 1968:
                raise PermissionError("unrecognized trial checkpoint")
            wh = [
                w
                for w in r.rows("show warehouses")
                if w.get("resource_monitor") == "OILGAS_V3_LIMIT"
            ]
            if len(wh) != 4 or any(
                w["state"] != "SUSPENDED" or str(w["auto_resume"]).lower() != "false"
                for w in wh
            ):
                raise PermissionError("compute active")
            if any(
                str(u["disabled"]).lower() != "true"
                for u in r.rows("show users like 'OILGAS%'")
            ):
                raise PermissionError("active service")
            usage = Decimal(check_monitor(r)["used_credits"])
            if usage > Decimal("0.65") or usage < Decimal("0.57"):
                raise PermissionError("monitor outside reviewed window")
            # Carry at least a quarter credit of additional compute exposure plus global headroom.
            db.execute(
                "insert into metered_windows select max(rowid),1968,900,? from reservations",
                (r.cur.sfqid,),
            )

    def reserve(self, operation, category, amount):
        if (
            not re.fullmatch("[A-Za-z0-9_-]{1,80}", operation)
            or category not in CAPS
            or type(amount) is not int
            or amount <= 0
        ):
            raise ValueError("invalid reservation")
        if (self.expires - datetime.now(timezone.utc)).total_seconds() < 3600:
            raise PermissionError("trial too close to expiration")
        with self.connection() as db:
            db.execute("begin immediate")
            totals, caps = self.exposure(db)
            if (
                sum(totals.values()) + amount > self.limit
                or totals.get(category, 0) + amount > caps[category]
            ):
                raise PermissionError("budget cap")
            db.execute(
                "insert into reservations(operation,category,amount) values(?,?,?)",
                (operation, category, amount),
            )

    def totals(self):
        with self.connection() as db:
            return self.exposure(db)[0]


def check_monitor(r):
    monitors = [
        m for m in r.rows("show resource monitors") if m["name"] == "OILGAS_V3_LIMIT"
    ]
    if (
        len(monitors) != 1
        or Decimal(monitors[0]["credit_quota"]) != 2
        or Decimal(monitors[0]["remaining_credits"]) < Decimal("0.5")
        or monitors[0]["frequency"] != "NEVER"
    ):
        raise PermissionError("dedicated monitor missing or exhausted")
    return monitors[0]


@contextmanager
def warehouse(r, budget, operation, role, seconds=120, kind="QUERY"):
    """Start one project X-Small window. Caller must enforce the requested wall time."""
    if (
        role not in ("COST_READER", "DEV_AUTHOR", "RELEASE_OWNER", "PROD_PROMOTE")
        or type(seconds) is not int
        or not 60 <= seconds <= 600
    ):
        raise ValueError("scope")
    env = "DEV" if role in ("COST_READER", "DEV_AUTHOR") else "PROD"
    if kind not in ("QUERY", "INDEX"):
        raise ValueError("warehouse class")
    name = f"OILGAS_{env}_{kind}_WH"
    if r.role != "ACCOUNTADMIN":
        raise PermissionError("monitor preflight requires administrator")
    check_monitor(r)
    wh = [w for w in r.rows("show warehouses") if w["name"] == name]
    if (
        len(wh) != 1
        or wh[0]["size"] != "X-Small"
        or wh[0]["state"] != "SUSPENDED"
        or str(wh[0]["auto_resume"]).lower() != "false"
        or wh[0]["resource_monitor"] != "OILGAS_V3_LIMIT"
        or int(wh[0]["auto_suspend"]) > 60
    ):
        raise PermissionError("warehouse out of policy")
    # Reserve a full extra minute of idle time and one 90-second statement.
    budget.reserve(operation, "warehouse", ((seconds + 150) * 1000 + 3599) // 3600)
    r.sql(f"alter warehouse {name} resume", "administrative resume")
    try:
        r.deadline = time.monotonic() + seconds
        r.switch(role)
        r.sql(f"use warehouse {name}")
        yield r
    finally:
        r.deadline = None
        r.switch("ACCOUNTADMIN")
        if any(
            w["name"] == name and w["state"] == "STARTED"
            for w in r.rows("show warehouses")
        ):
            r.sql(f"alter warehouse {name} suspend", "administrative suspension")
