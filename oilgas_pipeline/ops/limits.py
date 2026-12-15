"""Conservative, durable per-operation reservations for a single personal trial."""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import time
import re
import sqlite3

from ops.session import OUT

# Thousandths of one credit. Unused reservations are intentionally never refunded.
CAPS = {"warehouse": 2000, "inference": 1000, "index": 500, "serverless": 500}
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
            totals = dict(
                db.execute(
                    "select category,sum(amount) from reservations group by category"
                )
            )
            if (
                sum(totals.values()) + amount > self.limit
                or totals.get(category, 0) + amount > CAPS[category]
            ):
                raise PermissionError("budget cap")
            db.execute(
                "insert into reservations(operation,category,amount) values(?,?,?)",
                (operation, category, amount),
            )

    def totals(self):
        with self.connection() as db:
            return dict(
                db.execute(
                    "select category,sum(amount) from reservations group by category"
                )
            )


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
def warehouse(r, budget, operation, role, seconds=120):
    """Start one project X-Small window. Caller must enforce the requested wall time."""
    if (
        role not in ("COST_READER", "DEV_AUTHOR", "RELEASE_OWNER", "PROD_PROMOTE")
        or type(seconds) is not int
        or not 60 <= seconds <= 600
    ):
        raise ValueError("scope")
    env = "DEV" if role in ("COST_READER", "DEV_AUTHOR") else "PROD"
    name = f"OILGAS_{env}_QUERY_WH"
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
