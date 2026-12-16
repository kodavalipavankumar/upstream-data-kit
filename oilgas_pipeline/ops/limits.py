"""Conservative, durable per-operation reservations for a single personal trial."""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import json
import os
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
        self.limit = int(Decimal(str(verified_available)) * 1000) - 1000
        if self.limit <= 0:
            raise PermissionError("insufficient headroom")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute(
                "create table if not exists reservations (operation text primary key, category text, amount integer, recorded default current_timestamp)"
            )

    @classmethod
    def from_trial(cls, receipt, rates, path=None, *, latest=None):
        """Charge the full unsettled ledger against the latest free balance.
        This deliberately counts already billed project costs twice until settled.
        """
        from datetime import timedelta

        if path is None:
            current = OUT / "continuation.sqlite"
            path = current if current.exists() else OUT / "allowance.sqlite"
        balance = json.loads(Path(receipt).read_bytes())
        rate_sheet = json.loads(Path(rates).read_bytes())
        row = balance["rows"][0]
        observed = datetime.fromisoformat(row["observed_at"])
        now = datetime.now(timezone.utc)
        if (
            not balance["query"]
            or not rate_sheet["query"]
            or observed > now
            or row["date"] != observed.date().isoformat()
            or row["currency"] != "USD"
            or any(
                Decimal(row[k]) != 0
                for k in ("capacity_balance", "on_demand_consumption_balance")
            )
        ):
            raise PermissionError("unverified free trial")
        prices = {
            q["service_type"]: Decimal(q["effective_rate"])
            for q in rate_sheet["rows"]
            if q["currency"] == "USD"
            and q["date"] == row["date"]
            and q["rating_type"] == "COMPUTE"
        }
        if (
            not {"WAREHOUSE_METERING", "AI_SERVICES"} <= prices.keys()
            or min(prices.values()) <= 0
        ):
            raise PermissionError("missing compute rates")
        # Multiple rates for a service must never resolve to an arbitrary last row.
        compute = [
            Decimal(q["effective_rate"])
            for q in rate_sheet["rows"]
            if q["currency"] == "USD"
            and q["date"] == row["date"]
            and q["rating_type"] == "COMPUTE"
        ]
        if not all(rate.is_finite() and rate > 0 for rate in compute):
            raise PermissionError("invalid compute rate")
        available = Decimal(row["free_usage_balance"]) / max(compute)
        if latest is not None:
            # After UTC midnight a revised balance can arrive before the next
            # rate sheet. It can only reduce a still-valid witnessed entitlement.
            update = json.loads(Path(latest).read_bytes())
            next_row = update["rows"][0]
            revised = Decimal(next_row["free_usage_balance"])
            if (
                not update["query"]
                or next_row["date"] != row["date"]
                or not observed
                <= datetime.fromisoformat(next_row["observed_at"])
                <= now
                or next_row["currency"] != "USD"
                or not revised.is_finite()
                or any(
                    Decimal(next_row[k]) != 0
                    for k in ("capacity_balance", "on_demand_consumption_balance")
                )
            ):
                raise PermissionError("unverified balance revision")
            available = min(available, revised / max(compute))
        if not available.is_finite() or available <= 1:
            raise PermissionError("free entitlement exhausted")
        b = cls(available, observed + timedelta(days=1), path)
        b.pooled = True
        return b

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=2)
        try:
            with db:
                yield db
        finally:
            db.close()

    def exposure(self, db):
        if getattr(self, "pooled", False):
            return self.tally(db), dict.fromkeys(CAPS, self.limit)
        return self.tally(db, self.limit)

    @staticmethod
    def tally(db, limit=None):
        """Use a single ledger for legacy reservations and per-call leases."""
        totals = dict(
            db.execute(
                "select category,sum(amount) from reservations group by category"
            )
        )
        if any(k not in CAPS or type(v) is not int or v < 1 for k, v in totals.items()):
            raise PermissionError("invalid reservation history")
        caps = CAPS
        db.execute(
            "create table if not exists metered_windows (cutoff integer primary key, original integer, estimate integer, evidence text)"
        )
        marks = db.execute(
            "select cutoff,original,estimate,evidence from metered_windows order by cutoff"
        ).fetchall()
        # Every mark replaces the cumulative warehouse estimate through its
        # cutoff. Never add the discounts from successive observations.
        previous = 0
        for cutoff, original, estimate, evidence in marks:
            if cutoff <= previous:
                raise ValueError("overlapping settlements")
            previous = cutoff
            covered = db.execute(
                "select sum(amount) from reservations where rowid<=? and category='warehouse'",
                (cutoff,),
            ).fetchone()[0]
            if not evidence or original != covered or not 0 < estimate <= original:
                raise ValueError("invalid settlement")
        if marks:
            totals["warehouse"] -= original - estimate
            # After a measured settlement, unused estimates are fungible within
            # the original pooled spend. Preserve the dedicated monitor cap.
            if limit is not None:
                caps = dict.fromkeys(CAPS, limit)
                caps["warehouse"] = min(CAPS["warehouse"], limit)
        if db.execute(
            "select 1 from sqlite_master where type='table' and name='service_settlements'"
        ).fetchone():
            for category, cutoff, original, estimate, query in db.execute(
                "select category,cutoff,original,estimate,evidence from service_settlements"
            ):
                covered = db.execute(
                    "select sum(amount) from reservations where category=? and rowid<=?",
                    (category, cutoff),
                ).fetchone()[0]
                if (
                    category not in ("inference", "index", "serverless")
                    or not query
                    or original != covered
                    or estimate <= 0
                ):
                    raise ValueError("invalid service settlement")
                totals[category] -= original - estimate
        if db.execute(
            "select 1 from sqlite_master where type='table' and name='spend_leases'"
        ).fetchone():
            from ops.settlement import apply_settlements

            apply_settlements(db, totals)
        if limit is None:
            return totals
        return totals, caps

    def reconcile_idle(self, r):
        """Reconcile the same non-renewing monitor after a new idle window. Never deduct unmetered AI or service costs."""
        if r.role != "ACCOUNTADMIN":
            raise PermissionError("monitor authority")
        with self.connection() as db:
            db.execute("begin immediate")
            if db.execute(
                "select 1 from sqlite_master where name='spend_leases'"
            ).fetchone():
                raise PermissionError("use rolling monitor settlement")
            totals, _ = self.exposure(db)
            original, last = db.execute(
                "select sum(amount),max(rowid) from reservations where category='warehouse'"
            ).fetchone()
            prior = db.execute(
                "select coalesce(max(cutoff),0) from metered_windows"
            ).fetchone()[0]
            if prior and (not last or last <= prior):
                raise ValueError("no new warehouse window")
            reserved = totals.get("warehouse", 0)
            if reserved <= 0:
                raise PermissionError("no warehouse time to settle")
            wh = [
                w
                for w in r.rows("show warehouses")
                if w.get("resource_monitor") == "OILGAS_V3_LIMIT"
            ]
            from ops.preflight import WAREHOUSES
            from ops.session import SERVICES

            if (
                {w.get("name") for w in wh} != WAREHOUSES
                or len(wh) != 4
                or any(
                    w["state"] != "SUSPENDED"
                    or str(w["auto_resume"]).lower() != "false"
                    for w in wh
                )
            ):
                raise PermissionError("compute active")
            users = r.rows("show users like 'OILGAS%'")
            if {u["name"] for u in users} != {
                "OILGAS_" + s + "_SVC" for s in SERVICES
            } or any(str(u["disabled"]).lower() != "true" for u in users):
                raise PermissionError("active service")
            for service in r.rows("show cortex search services in account"):
                if service["database_name"].startswith("OILGAS_") and (
                    service["indexing_state"] != "SUSPENDED"
                    or service["serving_state"] != "SUSPENDED"
                ):
                    raise PermissionError("active project service")
            usage = Decimal(check_monitor(r, self)["used_credits"])
            from decimal import ROUND_CEILING

            if not usage.is_finite() or usage < 0:
                raise PermissionError("monitor amount")
            estimate = max(
                900, int((usage * 1000).to_integral_value(rounding=ROUND_CEILING)) + 330
            )
            if estimate >= reserved:
                raise PermissionError("no unused reservation")
            # Retain the historical 0.330 compute margin in addition to global headroom.
            db.execute(
                "insert into metered_windows select max(rowid),?,?,? from reservations",
                (original, estimate, r.cur.sfqid),
            )

    def reserve(self, operation, category, amount, *, feature=None, binding=None):
        if (
            not re.fullmatch("[A-Za-z0-9_-]{1,80}", operation)
            or category not in CAPS
            or type(amount) is not int
            or amount <= 0
        ):
            raise ValueError("invalid reservation")
        if (self.expires - datetime.now(timezone.utc)).total_seconds() < 3600:
            raise PermissionError("trial too close to expiration")
        if (
            self.path.resolve()
            in {OUT / "continuation.sqlite", OUT / "allowance.sqlite"}
            or os.environ.get("OILGAS_ALLOWANCE_DB")
            or os.environ.get("GITHUB_ACTIONS") == "true"
            and getattr(self, "pooled", False)
        ):
            from ops.allowance import _path, reserve

            if self.path.resolve() != _path("DB"):
                raise PermissionError("wrong allowance database")
            default = {"inference": "agent", "index": "search"}.get(category, category)
            return reserve(
                operation,
                feature or default,
                binding=binding or os.environ.get("OILGAS_ALLOWANCE_BINDING"),
                category=category,
                minimum=amount,
                legacy_limit=self.limit,
            )
        with self.connection() as db:
            db.execute("begin immediate")
            if db.execute(
                "select 1 from sqlite_master where name='spend_leases'"
            ).fetchone():
                raise PermissionError("shared allowance required")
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


def check_monitor(r, budget=None):
    expanded = budget is not None and getattr(budget, "pooled", False)
    monitors = [
        m for m in r.rows("show resource monitors") if m["name"] == "OILGAS_V3_LIMIT"
    ]
    if (
        len(monitors) != 1
        or (not expanded and Decimal(monitors[0]["credit_quota"]) != 2)
        or (
            expanded
            and not 2
            <= Decimal(monitors[0]["credit_quota"])
            <= Decimal(budget.limit) / 1000
        )
        or (
            expanded
            and (
                monitors[0]["suspend_at"] != "75%"
                or monitors[0]["suspend_immediately_at"] != "90%"
            )
        )
        or Decimal(monitors[0]["remaining_credits"]) < Decimal("0.5")
        or monitors[0]["frequency"] != "NEVER"
    ):
        raise PermissionError("dedicated monitor missing or exhausted")
    return monitors[0]


@contextmanager
def warehouse(r, budget, operation, role, seconds=120, kind="QUERY", *, service=None):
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
    if service is not None:
        identity = {
            "DEV_AUTHOR": "OILGAS_DEV_CI",
            "PROD_PROMOTE": "OILGAS_PROD_DEPLOY",
        }.get(role)
        if (
            not identity
            or service.role != identity
            or service.sql("select current_user(),current_role()").fetchone()
            != (identity + "_SVC", identity)
        ):
            raise PermissionError("warehouse service")
    monitor = check_monitor(r, budget)
    if getattr(budget, "pooled", False):
        required = Decimal(seconds + 150) / 3600
        threshold = Decimal(monitor["credit_quota"]) * Decimal("0.75")
        if Decimal(monitor["used_credits"]) + required >= threshold:
            raise PermissionError("window would cross monitor suspension")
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
        active = service if service is not None else r
        active.deadline = time.monotonic() + seconds
        if service is None:
            r.switch(role)
        active.sql(f"use warehouse {name}")
        yield active
    finally:
        active.deadline = None
        if r.role != "ACCOUNTADMIN":
            r.switch("ACCOUNTADMIN")
        if any(
            w["name"] == name and w["state"] == "STARTED"
            for w in r.rows("show warehouses")
        ):
            r.sql(f"alter warehouse {name} suspend", "administrative suspension")
        # A successful ALTER can return before SHOW reaches SUSPENDED.
        # Never let the next window inherit a running warehouse.
        until = time.monotonic() + 60
        while True:
            (row,) = [w for w in r.rows("show warehouses") if w["name"] == name]
            if (
                row["state"] == "SUSPENDED"
                and str(row["auto_resume"]).lower() == "false"
            ):
                break
            if time.monotonic() >= until:
                raise TimeoutError("verify warehouse suspension")
            time.sleep(1)
