import tempfile
from pathlib import Path
import unittest
import sqlite3
from datetime import datetime, timezone, timedelta
from ops.limits import Budget, warehouse


class Fixture:
    def __init__(self):
        self.role = "ACCOUNTADMIN"
        self.start = False
        self.remaining = "2"
        self.deadline = None

    def switch(self, role):
        self.role = role

    def sql(self, sql, *args):
        if sql.endswith("resume"):
            self.start = True
        if sql.endswith("suspend"):
            self.start = False

    def rows(self, sql):
        if sql == "show resource monitors":
            return [
                dict(
                    name="OILGAS_V3_LIMIT",
                    remaining_credits=self.remaining,
                    credit_quota="2",
                    frequency="NEVER",
                )
            ]
        return [
            dict(
                name="OILGAS_DEV_QUERY_WH",
                size="X-Small",
                state="STARTED" if self.start else "SUSPENDED",
                auto_resume=False,
                auto_suspend=60,
                resource_monitor="OILGAS_V3_LIMIT",
            )
        ]


class Limits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "budget.sqlite"
        self.expiry = datetime.now(timezone.utc) + timedelta(days=1)
        self.b = Budget(5, self.expiry, self.path)

    def test_delayed_balance_cannot_extend_or_increase_funds(self):
        import json

        now = datetime.now(timezone.utc) - timedelta(minutes=1)
        old, rates, new = [self.path.parent / p for p in ("old", "rates", "new")]
        row = dict(
            date=now.date().isoformat(),
            observed_at=now.isoformat(),
            currency="USD",
            free_usage_balance="12",
            capacity_balance="0",
            on_demand_consumption_balance="0",
        )

        def write(path, *rows):
            path.write_text(json.dumps({"query": "receipt", "rows": rows}))

        write(old, row)
        write(
            rates,
            *(
                dict(row, rating_type="COMPUTE", service_type=kind, effective_rate="2")
                for kind in ("WAREHOUSE_METERING", "AI_SERVICES")
            ),
        )
        for balance, expected in (("11", 4500), ("16", 5000)):
            write(new, dict(row, free_usage_balance=balance))
            b = Budget.from_trial(old, rates, self.path, latest=new)
            self.assertEqual(b.limit, expected)
            self.assertEqual(b.expires, now + timedelta(days=1))
        write(new, dict(row, on_demand_consumption_balance="1"))
        with self.assertRaises(PermissionError):
            Budget.from_trial(old, rates, self.path, latest=new)

    def test_restart_and_duplicates(self):
        self.b.reserve("attempt", "inference", 100)
        b = Budget(5, self.expiry, self.path)
        with self.assertRaises(sqlite3.IntegrityError):
            b.reserve("attempt", "inference", 100)
        with self.assertRaises(PermissionError):
            b.reserve("attempt2", "inference", 1501)
        self.assertEqual(b.totals(), {"inference": 100})

    def test_expiry_and_cap(self):
        for v in [-1, 0, 0.5, 1]:
            with self.assertRaises(PermissionError):
                Budget(v, self.expiry, self.path)
        for v in (-1, False, 1.1):
            with self.assertRaises(ValueError):
                self.b.reserve("bad", "index", v)
        with self.assertRaises(PermissionError):
            Budget(5, self.expiry - timedelta(days=2), self.path).reserve(
                "bad", "index", 1
            )
        with self.assertRaises(PermissionError):
            Budget(1.01, self.expiry, self.path).reserve("small", "index", 11)
        with self.assertRaises(PermissionError):
            self.b.reserve("too_much", "warehouse", 2001)

    def test_monitor(self):
        fake = Fixture()
        fake.remaining = "0.49"
        with self.assertRaises(PermissionError):
            with warehouse(fake, self.b, "probe", "DEV_AUTHOR"):
                self.fail()
        self.assertFalse(fake.start)
        self.assertFalse(self.b.totals())
        fake.remaining = "2"
        with self.assertRaises(ValueError):
            with warehouse(fake, self.b, "probe", "ACCOUNTADMIN"):
                self.fail()

    def test_delayed_suspend(self):
        from unittest.mock import patch

        fake = Fixture()
        rows = fake.rows
        pending = ["SUSPENDING", "SUSPENDED"]

        def delayed(statement):
            result = rows(statement)
            if (
                statement == "show warehouses"
                and getattr(fake, "stop", False)
                and not fake.start
            ):
                result[0]["state"] = pending.pop(0)
            return result

        fake.rows = delayed
        with patch("ops.limits.time.sleep") as sleep:
            with warehouse(fake, self.b, "two_windows", "DEV_AUTHOR"):
                fake.stop = True
            sleep.assert_called_once_with(1)
        self.assertFalse(pending)

    def test_suspend_after_failure(self):
        fake = Fixture()
        with self.assertRaises(ArithmeticError):
            with warehouse(fake, self.b, "probe", "DEV_AUTHOR") as active:
                self.assertTrue(active.start)
                self.assertIsNotNone(active.deadline)
                self.assertEqual(fake.role, "DEV_AUTHOR")
                raise ArithmeticError()
        self.assertFalse(fake.start)
        self.assertIsNone(fake.deadline)
        self.assertEqual(self.b.totals(), {"warehouse": 75})
