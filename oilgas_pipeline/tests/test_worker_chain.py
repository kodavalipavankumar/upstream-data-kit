"""Exercise the real controller with external jobs, credentials and Snowflake boundaries substituted."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai.control_plane.inventory import _sign
from ai.control_plane.trust import atomic, read
from ai.release.handoff import commitment
from ai.release.snapshot import digest
from ops import delivery, lifecycle as life, release_action


class Sequence(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.folder = Path(root.name)
        self.keys = {
            k: Ed25519PrivateKey.generate()
            for k in ("owner", "validator", "custodian", "consumer", "promoter")
        }
        self.public = {
            k: key.public_key().public_bytes_raw().hex() for k, key in self.keys.items()
        }
        self.seal = digest("synthetic seal")
        self.sha = "a" * 40
        (self.folder / "BUILDS" / self.sha / "oilgas_pipeline").mkdir(parents=True)
        self.manifest = dict(commit=self.sha, release="R0010", environment="PROD")
        self.graph = dict(
            environment="PROD",
            review_digest=digest("review"),
            config=dict(source_snapshot=digest("snapshot")),
        )
        self.accounts = "SYNTHETIC"
        self.jobs = []
        log = patch("builtins.print")
        log.start()
        self.addCleanup(log.stop)
        for name in (
            "PRIMARY_PROOFS",
            "PRE_SMOKE",
            "POST_SMOKE",
            "ACTIVE_SMOKE",
            "QUALIFICATION",
        ):
            atomic(self.folder / name, dict(case=name))
        for obj, name, fn in (
            (life, "private", lambda name: self.folder / name),
            (life, "builds", lambda root: dict(control=digest("test"))),
            (life, "wait_ready", lambda port, timeout: None),
            (life, "status", lambda: dict(policy=digest("permit"))),
            (life, "signer", lambda actor, keys: self.keys[actor]),
            (life, "lease_attempt", lambda op: 1),
            ("ops.allowance", "operation_status", lambda op: {}),
            ("ai.release.verify", "verify", lambda *a: (self.manifest, self.graph, {})),
            (life.subprocess, "run", self.invoke),
        ):
            active = (
                patch(obj + "." + name, fn)
                if isinstance(obj, str)
                else patch.object(obj, name, fn)
            )
            active.start()
            self.addCleanup(active.stop)

    def invoke(self, argv, **options):
        self.jobs.append((argv, options))
        raw = (
            ('{"seal":"' + self.seal + '"}').encode()
            if "seal" in argv
            else b" ".join(
                digest(dict(case=name)).encode()
                for name in (
                    "PRIMARY_PROOFS",
                    "PRE_SMOKE",
                    "POST_SMOKE",
                    "ACTIVE_SMOKE",
                    "QUALIFICATION",
                )
            )
        )
        return SimpleNamespace(returncode=0, stdout=raw)

    def data(self, action="promote"):
        folder = self.folder / action
        folder.mkdir()
        plan = dict(
            protocol="deployment/2",
            action=action,
            sha=self.sha,
            release=self.manifest["release"],
            operation="sample",
            prior=dict(release="R0011", digest=digest("prior"))
            if action == "rollback"
            else None,
            components=dict(control=digest("test")),
            evidence=dict(
                artifact=digest(self.manifest),
                review=self.graph["review_digest"],
                source=self.graph["config"]["source_snapshot"],
            ),
            target=None if action == "promote" else self.seal,
            timeout_seconds=17,
        )
        end = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        envelope = _sign(self.keys["owner"], "deployment", self.accounts, end, plan)
        return envelope, self.accounts, plan, life.chain(action), self.public, folder

    def advance(self, data, until=None):
        while True:
            state, name, _, _ = life.stage_state(data)
            if name == until:
                return state
            self.assertEqual(state, "pending")
            actor = life.STAGES[name][0]
            self.assertEqual(life.tick(data, actor), "continue")

    def test_qualification_to_dark_cutover_then_live_and_recovery_builds(self):
        for action in ("promote", "rollback", "renew"):
            self.jobs.clear()
            data = self.data(action)
            self.assertEqual(self.advance(data), "completed")
            commands = [job[0] for job in self.jobs]
            self.assertEqual(len(commands), len(life.checklist(action)))
            self.assertEqual(
                len(set(opts["env"]["OILGAS_LIFECYCLE_RUN"] for _, opts in self.jobs)),
                len(commands),
            )
            if action == "renew":
                self.assertFalse(any("commit" in row for row in commands))
                continue
            labels = [row[4] for row in commands if row[3] == "ops.release_action"]
            self.assertEqual(
                labels,
                [
                    "begin",
                    "record",
                    "commit",
                    "record-canary",
                    "confirm",
                    "record-active",
                    "verify",
                ],
            )
            lanes = [
                row[row.index("--lane") + 1]
                for row in commands
                if row[3] == "ops.protected" and "--lane" in row
            ]
            self.assertEqual(
                lanes, ["validation"] * 2 + ["canary"] * 2 + ["active"] * 2
            )
            if action == "rollback":
                self.assertFalse(
                    any("seal" in row or "collect" in row for row in commands)
                )
            else:
                self.assertTrue(any("collect" in row for row in commands))
                self.assertEqual(
                    read(data[-1] / "seal.json")["body"]["payload"]["target"], self.seal
                )

    def test_interruption_keeps_history_and_prevents_concurrent_execution(self):
        data = self.data()
        with life.locked(data[-1]), self.assertRaises(sqlite3.OperationalError):
            life.tick(data, "owner")
        with (
            patch.object(life.subprocess, "run", side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            life.tick(data, "owner")
        self.assertEqual(life.stage_state(data)[0], "failed")
        self.assertEqual(life.tick(data, "owner"), "wait")
        self.assertEqual(life.tick(data, "owner", resume=True), "continue")
        self.assertEqual(len(list(data[-1].glob("delivery.*.start"))), 2)
        self.assertEqual(
            read(data[-1] / "delivery.json")["body"]["payload"]["attempt"], 2
        )
        self.assertTrue((data[-1] / "delivery.00000001.failed").exists())
        with self.assertRaises(FileExistsError):
            atomic(data[-1] / "delivery.json", dict(overwrite=True))
        atomic(data[-1] / "commit.json", dict(wrong="order"))
        with self.assertRaises(PermissionError):
            life.stage_state(data)

    def test_automatic_promoter_quarantine_after_failed_smoke(self):
        @contextmanager
        def promoter(*args):
            yield Mock(cur=SimpleNamespace(sfqid="query"))

        data = self.data("rollback")
        self.advance(data, "consumer-score")
        with (
            patch.object(
                life.subprocess, "run", return_value=SimpleNamespace(returncode=1)
            ),
            self.assertRaises(PermissionError),
        ):
            life.tick(data, "validator")
        with (
            patch.object(release_action, "promoter", promoter),
            patch.object(
                release_action,
                "journal",
                side_effect=["VERIFY_CONSUMER_OR_ROLL_BACK", "QUARANTINED"],
            ),
            patch.object(release_action, "transition") as mutate,
        ):
            self.assertEqual(life.tick(data, "promoter"), "stop")
            self.assertEqual(mutate.call_args.args[-2], "QUARANTINE")
        self.assertEqual(life.stage_state(data)[0], "aborted")
        self.assertFalse((data[-1] / "confirm.json").exists())
        self.assertEqual(life.tick(data, "owner"), "stop")
        self.assertEqual(self.jobs[-1][0][-3:], ["withdraw", "--attempt", "1"])
        before = len(self.jobs)
        self.assertEqual(life.tick(data, "owner"), "stop")
        self.assertEqual(len(self.jobs), before)

    def test_incompatible_installed_predecessor_fails_before_selection(self):
        data = self.data("rollback")
        with (
            patch.object(
                life, "builds", return_value={"control": digest("other release")}
            ),
            self.assertRaisesRegex(PermissionError, "installed component"),
        ):
            life.tick(data, "owner")
        self.assertFalse(self.jobs)

    def test_lost_commit_replays_journal_without_new_submit(self):
        plan = dict(release="R0010", operation="sample", prior=None, action="promote")
        with (
            patch.object(
                release_action, "journal", return_value="VERIFY_ACTIVE_OR_QUARANTINE"
            ),
            patch.object(release_action, "transition") as submit,
        ):
            self.assertEqual(
                release_action.apply(None, "confirm", plan, self.seal),
                "VERIFY_ACTIVE_OR_QUARANTINE",
            )
            submit.assert_not_called()
        with (
            patch(
                "ops.allowance.operation_attempts",
                return_value={"op": (1, "uncertain")},
            ),
            patch.object(life, "lease_attempt", self.actual),
        ):
            with self.assertRaises(PermissionError):
                life.lease_attempt("run")

    actual = staticmethod(life.lease_attempt)


class Delivery(unittest.TestCase):
    def test_lost_dispatch_response_only_queries_the_bound_run(self):
        binding = dict(sha="d" * 40)
        run = dict(
            id=17,
            run_number=42,
            head_sha=binding["sha"],
            run_attempt=1,
            status="completed",
            conclusion="success",
        )
        record = dict(binding=digest(binding), phase="stage", number="42")
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            atomic(folder / "stage.start", record)
            atomic(folder / "stage.start.refused", dict(intent=digest(record)))
            atomic(folder / "stage.00000001.start", record)
            with patch.object(
                delivery,
                "github",
                side_effect=[{"workflow_runs": []}, {"workflow_runs": [run]}, run, run],
            ) as provider:
                with self.assertRaises(delivery.Pending):
                    delivery.dispatch(binding, {}, "stage", folder)
                for _ in range(2):
                    self.assertEqual(
                        delivery.dispatch(binding, {}, "stage", folder), "17"
                    )
                self.assertFalse(
                    any("submit" in call.kwargs for call in provider.call_args_list)
                )

    def test_authenticated_job_and_ciphertext_binding(self):
        manifest = dict(environment="PROD", release="R0012", commit="d" * 40)
        blob = digest("ciphertext")
        marker = commitment(manifest, "deploy", 42, blob)
        repo = dict(id=17)
        run = dict(
            id=42,
            head_sha=manifest["commit"],
            head_branch="lab-production",
            path=".github/workflows/production.yml",
            run_number=3,
            run_attempt=1,
            event="workflow_dispatch",
            status="completed",
            conclusion="success",
            repository=repo,
            head_repository=repo,
            updated_at="time",
        )
        jobs = dict(
            total_count=2,
            jobs=[
                dict(
                    name=name,
                    run_id=42,
                    head_sha=run["head_sha"],
                    run_attempt=1,
                    conclusion="success",
                    steps=[dict(name=step, conclusion="success")],
                )
                for name, step in (
                    ("candidate", "Deploy"),
                    ("control-handoff", "Delivery " + marker),
                )
            ],
        )
        binding = dict(repo=17, owner=16, sha=manifest["commit"])
        self.assertEqual(
            delivery.verify_run(binding, "deploy", run, jobs, manifest, blob)["marker"],
            marker,
        )
        for job, receipt in (
            (dict(run, head_sha="b" * 40), blob),
            (dict(run, run_attempt=2), blob),
            (run, digest("changed packet")),
            (dict(run, id=43), blob),
        ):
            with self.assertRaises(PermissionError):
                delivery.verify_run(binding, "deploy", job, jobs, manifest, receipt)
        jobs["jobs"][0]["steps"][0]["conclusion"] = "skipped"
        with self.assertRaises(PermissionError):
            delivery.verify_run(binding, "deploy", run, jobs, manifest, blob)

    def test_azure_template_proof_uses_authenticated_run(self):
        binding = dict(
            sha="b" * 40,
            azure=dict(
                project="https://example.invalid/org/project",
                definition=11,
                repository="repo",
                stage=15,
            ),
        )
        manifest = dict(environment="PROD", release="R0011")
        marker = commitment(manifest, "stage", 15)
        result = dict(
            id=15,
            definition=dict(id=11),
            repository=dict(id="repo"),
            sourceBranch="refs/heads/main",
            sourceVersion=binding["sha"],
            reason="manual",
            status="completed",
            result="succeeded",
            tags=["delivery-" + marker],
            finishTime="time",
        )
        with (
            patch.dict(os.environ, OILGAS_AZURE_PROJECT=binding["azure"]["project"]),
            patch.object(delivery, "private"),
            patch.object(
                delivery.requests,
                "get",
                return_value=Mock(status_code=200, json=lambda: result),
            ) as request,
        ):
            self.assertEqual(
                delivery.azure(binding, "stage", manifest)["marker"], marker
            )
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            result["sourceVersion"] = "d" * 40
            with self.assertRaises(PermissionError):
                delivery.azure(binding, "stage", manifest)
