import concurrent.futures
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ops import allowance as a
from ops.limits import Budget
from ops.settlement import settle

SHA = "f" * 40


def query(i):
    return f"00000000-0000-0000-0000-{i:012d}"


class AllowanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = root / "signed-policy"
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw().hex()
        (root / "public").write_text(self.public)
        (root / "signer").write_text(self.key.private_bytes_raw().hex())
        db = root / "continuation.sqlite"
        self.now = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
        self.budget = Budget(8, datetime.now(timezone.utc) + timedelta(days=1), db)
        self.budget.reserve("previous", "warehouse", 100)
        self.enterContext(patch.object(a, "OUT", root))
        self.enterContext(patch.object(a, "_now", side_effect=lambda: self.now))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "OILGAS_ALLOWANCE_KEY": str(root / "public"),
                    "OILGAS_ALLOWANCE_ISSUER": str(root / "signer"),
                    "OILGAS_ALLOWANCE_DB": str(db),
                    "OILGAS_ALLOWANCE_POLICY": str(self.config),
                    "SNOWFLAKE_ACCOUNT": "fixture",
                    "GITHUB_ACTIONS": "false",
                    "RUNNER_TEMP": str(root),
                },
            )
        )
        with a.database(read=True) as conn:
            self.anchor = a.anchor(conn)
        self.write()

    def sign(self, data):
        return dict(payload=data, signature=self.key.sign(a.canonical(data)).hex())

    def write(
        self,
        *,
        sequence=1,
        remaining=160,
        concurrent=2,
        limit=600,
        failures=2,
        **changes,
    ):
        now = self.now.isoformat()
        expires = (self.now + timedelta(hours=2)).isoformat()
        cfg = dict(
            bindings=[SHA],
            category="inference",
            milli=80,
            units=80,
            quota="agent",
            seconds=90,
            retries=1,
            calls=8,
            failure_limit=failures,
            window_seconds=300,
        )
        p = dict(
            kind="trial-v1",
            account=a.account(),
            sequence=sequence,
            anchor=self.anchor,
            observed_at=now,
            issued_at=now,
            expires=expires,
            trial_end=expires,
            date=now[:10],
            currency="USD",
            capacity_balance="0",
            on_demand_consumption_balance="0",
            trial_only=True,
            balance_query=query(1),
            rate_query=query(2),
            free_usage_balance="3.5",
            compute_rates=["2", "3.5"],
            buffer_milli=400,
            limit_milli=limit,
            features=dict(agent=cfg),
            concurrent=concurrent,
            per_call_milli=100,
            quotas=dict(
                agent=dict(
                    through=1,
                    query=query(3),
                    observed_at=now,
                    expires=expires,
                    remaining_milli=remaining,
                )
            ),
        )
        self.config.write_text(json.dumps(self.sign(dict(p, **changes))))

    def test_metadata_preview_and_legacy(self):
        before = a.status()
        self.assertEqual(before["remaining_milli"], 500)
        self.assertEqual(
            a._acquire("try", "agent", SHA, preview=True)["after_milli"], 420
        )
        self.assertEqual(a.status(), before)
        self.budget.reserve("request", "inference", 60, binding=SHA)
        self.assertEqual(
            a.status()["reserved_milli"], {"warehouse": 100, "inference": 80}
        )
        with self.assertRaises(PermissionError):
            self.budget.reserve("large", "inference", 81, binding=SHA)
        with self.assertRaises(PermissionError):
            self.budget.reserve("request", "inference", 60, binding=SHA)
        with (
            self.assertRaises(PermissionError),
            patch.dict(os.environ, {"OILGAS_ALLOWANCE_DB": ""}),
        ):
            self.budget.reserve("escape", "inference", 60, binding=SHA)

    def test_nested_request_reuses_only_matching_open_lease(self):
        with patch.dict(os.environ, {"OILGAS_ALLOWANCE_BINDING": SHA}):
            with a.lease("paid", "agent", binding=SHA) as hold:
                with a.request_lease("agent", hold=hold) as nested:
                    self.assertEqual(hold.id, nested.id)
                    self.assertEqual(a.status()["remaining_milli"], 420)
                with (
                    self.assertRaises(PermissionError),
                    a.request_lease("mcp", hold=hold),
                ):
                    self.fail("wrong quota")
            with (
                self.assertRaises(PermissionError),
                a.request_lease("agent", hold=hold),
            ):
                self.fail("closed lease")
            with a.request_lease("agent"):
                self.assertEqual(a.status()["remaining_milli"], 340)

    def test_atomic_and_restart(self):
        self.write(concurrent=1)

        def attempt(i):
            try:
                a.reserve("work" + str(i), "agent", binding=SHA)
                return True
            except PermissionError:
                return False

        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(attempt, range(6))), 1)
        self.now += timedelta(minutes=2)
        self.assertEqual(a.status()["expired_pending"], 1)
        self.assertEqual(a.status()["feature_remaining_milli"], {"agent": 80})
        self.assertTrue(attempt(6))
        self.now += timedelta(minutes=2)
        self.assertFalse(attempt(7))
        self.write(sequence=2, concurrent=1, remaining=800)
        a.reserve("next", "agent", binding=SHA)
        self.write(sequence=1)
        with self.assertRaises(PermissionError):
            a.status()

    def test_closed_without_valid_entitlement(self):
        for changes in [
            dict(capacity_balance="1"),
            dict(remaining=0),
            dict(buffer_milli=900),
            dict(trial_only=False),
            dict(rate_query=query(1)),
            dict(compute_rates=[]),
            dict(limit=170),
            dict(anchor=dict(through=1, digest="f" * 64)),
        ]:
            self.write(**changes)
            with self.assertRaises(PermissionError):
                a.reserve("x", "agent", binding=SHA)
        self.write()
        with self.assertRaises(PermissionError):
            a.reserve("x", "agent", binding="0" * 40)
        with self.assertRaises(PermissionError):
            a.reserve("x", "planning", binding=SHA)
        self.now += timedelta(days=1)
        with self.assertRaises(PermissionError):
            a.reserve("x", "agent", binding=SHA)

    def test_expired_feature_does_not_block_other_verified_features(self):
        envelope = json.loads(self.config.read_bytes())
        policy = envelope["payload"]
        policy["quotas"]["warehouse"] = policy["quotas"]["agent"].copy()
        policy["quotas"]["agent"]["expires"] = (
            self.now + timedelta(seconds=1)
        ).isoformat()
        policy["features"]["warehouse"] = dict(
            policy["features"]["agent"], category="warehouse", quota="warehouse"
        )
        self.config.write_text(json.dumps(self.sign(policy)))
        self.now += timedelta(seconds=2)
        self.assertIsNone(a.status()["feature_remaining_milli"]["agent"])
        with self.assertRaises(PermissionError):
            a.reserve("closed", "agent", binding=SHA)
        with a.lease("open", "warehouse", binding=SHA):
            pass

    def test_retries_circuit_and_hold(self):
        self.write(remaining=400)
        with self.assertRaises(RuntimeError), a.lease("oops", "agent", binding=SHA):
            raise RuntimeError
        with (
            self.assertRaises(PermissionError),
            a.lease("oops", "agent", binding=SHA, attempt=2) as hold,
        ):
            self.now += timedelta(minutes=2)
            hold.check()
        with self.assertRaises(PermissionError):
            a.reserve("oops", "agent", binding=SHA, attempt=3)
        with self.assertRaises(PermissionError):
            a.reserve("circuit", "agent", binding=SHA)
        self.now += timedelta(minutes=6)
        a.reserve("cooldown", "agent", binding=SHA)

    def test_hosted_job_binding_and_consumption(self):
        ref = "refs/heads/main"
        kw = dict(
            workflow="sync.yml",
            job="sync",
            ref=ref,
            owner_id=11,
            repo_id=12,
            run_number=9,
        )
        permit = a.issue("sync", "agent", binding=SHA, **kw)
        self.assertEqual(a.status()["remaining_milli"], 420)
        with self.assertRaises(PermissionError):
            a.issue("sync", "agent", binding=SHA, **kw)
        env = dict(
            GITHUB_ACTIONS="true",
            GITHUB_JOB="sync",
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_REF=ref,
            GITHUB_REPOSITORY="owner/repo",
            GITHUB_REPOSITORY_OWNER_ID="11",
            GITHUB_REPOSITORY_ID="12",
            GITHUB_RUN_ATTEMPT="1",
            GITHUB_RUN_NUMBER="9",
            GITHUB_WORKFLOW_REF="owner/repo/.github/workflows/sync.yml@" + ref,
            GITHUB_SHA=SHA,
            OILGAS_ALLOWANCE_PUBLIC=self.public,
            OILGAS_ALLOWANCE_PERMIT=permit,
        )
        with patch.dict(os.environ, env):
            for field in (
                "GITHUB_RUN_ATTEMPT",
                "GITHUB_JOB",
                "GITHUB_RUN_NUMBER",
                "GITHUB_REPOSITORY_ID",
                "GITHUB_WORKFLOW_REF",
                "GITHUB_REF",
                "SNOWFLAKE_ACCOUNT",
                "GITHUB_SHA",
                "GITHUB_EVENT_NAME",
                "GITHUB_REPOSITORY_OWNER_ID",
                "OILGAS_ALLOWANCE_PUBLIC",
            ):
                with (
                    self.assertRaises(PermissionError),
                    patch.dict(os.environ, {field: "22"}),
                    a.lease("sync", "agent", binding=SHA),
                ):
                    self.fail("unexpected dispatch")
            with a.lease("sync", "agent", binding=SHA) as hold:
                hold.check()
            with (
                self.assertRaises(FileExistsError),
                a.lease("sync", "agent", binding=SHA),
            ):
                self.fail("duplicate")
            self.now += timedelta(minutes=2)
            with (
                self.assertRaises(PermissionError),
                a.lease("sync", "agent", binding=SHA),
            ):
                self.fail("expired")

    def test_posted_correction_lag_idempotence_and_preserved_holds(self):
        with a.lease("first", "agent", binding=SHA) as first:
            pass
        a.reserve("other", "agent", binding=SHA)
        event = dict(
            kind="posted-day-v1",
            account=a.account(),
            day=self.now.date().isoformat(),
            balance_query=query(1),
            invoice_query=query(4),
            currency_query=query(5),
            proof="b" * 64,
            billed={"CORTEX_AGENTS": "0.011"},
            usage_usd="0.02",
            complete=True,
            reflected_in_balance=True,
            holds=[first.id],
        )

        def proof(**changes):
            return self.sign(dict(event, observed_at=self.now.isoformat(), **changes))

        with self.assertRaises(PermissionError):
            settle(proof())
        self.now += timedelta(days=5)
        self.write(sequence=2)
        for bad in (
            dict(holds=[first.id] * 2),
            dict(holds=["f" * 64]),
            dict(day="2026-01-01"),
            dict(complete=False),
            dict(reflected_in_balance=False),
        ):
            with self.assertRaises(PermissionError):
                settle(proof(**bad))
        ok = proof()
        self.assertEqual(settle(ok)["change_milli"], -80)
        self.assertEqual(settle(ok)["state"], "already applied")
        self.assertEqual(
            a.status()["reserved_milli"], {"inference": 80, "warehouse": 100}
        )
        self.assertEqual(a.status()["feature_remaining_milli"]["agent"], 0)
        self.now += timedelta(seconds=4)
        self.write(sequence=3)
        self.assertEqual(settle(proof(holds=[]))["change_milli"], 80)
        self.assertEqual(a.status()["reserved_milli"]["inference"], 160)
        self.assertEqual(settle(ok)["change_milli"], 0)
        forged = proof()
        forged["payload"]["usage_usd"] = str(Decimal("1"))
        with self.assertRaises(PermissionError):
            settle(forged)
