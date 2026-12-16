"""Nonqualifying cryptographic protocol tests. No production roots or credentials."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ai.control_plane.qualification import metrics, THRESHOLDS, supplement, policy
from ai.control_plane.trust import decode, signed
from ai.release.snapshot import digest, canonical
from ai.ci.identity import dispatch
from ops.lifecycle import authorized_build, chain, pending, validate
from ops.protected import put, stage
from ops.release_action import apply


def envelope(key, kind, payload, offset=0):
    time = datetime.now(timezone.utc)
    body = dict(
        purpose=kind,
        payload=payload,
        version="oilgas/1",
        issued=(time + timedelta(seconds=offset)).isoformat(),
        expires=(time + timedelta(minutes=10)).isoformat(),
        audience="account",
    )
    return dict(body=body, signature=key.sign(canonical(body)).hex())


class Trust(unittest.TestCase):
    def setUp(self):
        self.keys = {
            k: Ed25519PrivateKey.generate()
            for k in ("owner", "validator", "custodian", "promoter", "consumer")
        }
        self.roots = {
            k: v.public_key().public_bytes_raw().hex() for k, v in self.keys.items()
        }

    def test_thresholds(self):
        r = {k: {"pass": v, "total": 100} for k, v in THRESHOLDS.items()}
        for k in ("matched_numbers", "context_required"):
            r[k] = {
                "E1": {"pass": 18, "total": 20},
                "E5": {"pass": 19, "total": 20},
                "optimization_enabled": True,
            }
        for k in ("simple", "complex"):
            r[k] = {
                m: dict(baseline="1", observed="1.2", n=10, matched_scope=digest(m))
                for m in ("cost", "latency")
            }
        metrics(r)
        for k in THRESHOLDS:
            bad = deepcopy(r)
            bad[k]["pass"] -= 1
            with self.assertRaises(PermissionError):
                metrics(bad)
        for x in ("1.201", "NaN", 0):
            bad = deepcopy(r)
            bad["complex"]["cost"]["observed"] = x
            with self.assertRaises(PermissionError):
                metrics(bad)
        r["context_required"]["E5"]["pass"] = 18
        with self.assertRaises(PermissionError):
            metrics(r)

    def test_context_replay_and_wrong_signer(self):
        e = envelope(self.keys["validator"], "stage", dict(data=1))
        with self.assertRaises(InvalidSignature):
            signed(e, self.roots["owner"], "stage", "account")
        for args in [("stage", "other"), ("inventory", "account")]:
            with self.assertRaises(PermissionError):
                signed(e, self.roots["validator"], *args)
        with self.assertRaises(PermissionError):
            signed(
                e,
                self.roots["validator"],
                "stage",
                "account",
                now=datetime.now(timezone.utc) + timedelta(days=1),
            )
        with self.assertRaises(ValueError):
            decode('{"a":0,"a":1}')
        with self.assertRaises(ValueError):
            decode("[Infinity]")
        with self.assertRaises(PermissionError):
            policy({}, dict(owner="a" * 64, validator="a" * 64, custodian="b" * 64))

    def test_blind_chronology_and_substitution(self):
        k = self.keys["custodian"]
        pub = self.roots["custodian"]
        scope = dict(corpus=digest("docs"), manifest=digest("graph"))
        ids = [digest("first"), digest("second")]
        signed_at = datetime.now(timezone.utc)

        def at(seconds):
            return (signed_at + timedelta(seconds=seconds)).isoformat()

        rows = [
            dict(
                request_id=uuid4().hex,
                case_hash=i,
                reference=digest(i),
                score="PASS",
                lane="validation",
                executed=at(-4),
                trace=digest([i]),
                evidence=digest(["e", i]),
            )
            for i in ids
        ]
        freeze = dict(
            protocol="blind-v2",
            case_root=digest(sorted(ids)),
            gold_root=digest(sorted([r["case_hash"], r["reference"]] for r in rows)),
            corpus=scope["corpus"],
            count=2,
            custodian=digest(pub),
            nonce=digest("scope"),
        )
        fixed = envelope(k, "blind-freeze", freeze, -10)
        proof = dict(
            started=at(-7),
            finished=at(-2),
            scope=scope,
            executions=rows,
            freeze=digest(fixed),
        )

        def verify(data, seen=None, primary=None):
            return supplement(
                fixed,
                envelope(k, "blind-result", data),
                pub,
                "account",
                scope,
                seen or set(),
                primary or set(),
            )

        self.assertEqual(len(verify(proof)), 64)
        for p in [
            dict(proof, started=at(-11)),
            dict(proof, executions=[rows[1]] * 2),
            dict(
                proof, executions=[rows[0], dict(rows[1], reference=digest("forged"))]
            ),
            dict(proof, scope={}),
        ]:
            with self.assertRaises(PermissionError):
                verify(p)
        with self.assertRaises(PermissionError):
            verify(proof, {rows[0]["request_id"]})
        with self.assertRaises(PermissionError):
            verify(proof, primary=set(ids))

    def test_rollback_chain(self):
        plan = dict(
            operation="test",
            action="rollback",
            target=digest("target"),
            sha="a" * 40,
            release="R0009",
            roots=digest(self.roots),
            components={},
            timeout_seconds=20,
            prior=dict(release="R0010", digest=digest("prior")),
            evidence={
                k: digest(k)
                for k in (
                    "source",
                    "native_git",
                    "ci",
                    "development",
                    "comparison",
                    "review",
                    "artifact",
                    "entitlement",
                )
            },
        )
        with patch("ops.lifecycle.builds", return_value={}):
            self.assertEqual(validate(plan, self.roots, "rollback"), chain("rollback"))
            for wrong in (
                dict(plan, prior=None),
                dict(plan, release="R0002"),
                dict(plan, target=""),
                dict(plan, action="promote"),
                dict(plan, components={"x": "y"}),
            ):
                with self.assertRaises(PermissionError):
                    validate(wrong, self.roots, "rollback")
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            order = envelope(self.keys["owner"], "deployment", plan)
            context = order, "account", plan, chain("rollback"), self.roots, folder
            self.assertEqual(pending(context)[0], "select")
            data = dict(
                previous=digest(order),
                name="select",
                actor="owner",
                operation="test",
                evidence=digest("fixture"),
                target=plan["target"],
                result="completed",
            )
            put(folder / "select.json", envelope(self.keys["owner"], "stage", data))
            self.assertEqual(pending(context)[0], "begin")
            put(
                folder / "begin.json",
                envelope(self.keys["owner"], "stage", dict(data, name="begin")),
            )
            with self.assertRaises(InvalidSignature):
                pending(context)

    def test_journal_restart_and_role(self):
        plan = dict(
            release="R0010",
            operation="op",
            action="promote",
            prior=dict(release="R0009", digest="a" * 64),
        )
        done = "VERIFY_CONSUMER_OR_ROLL_BACK"
        with (
            patch("ops.release_action.journal", return_value=done),
            patch("ops.release_action.transition") as submit,
        ):
            self.assertEqual(apply(None, "commit", plan, "b" * 64), done)
            submit.assert_not_called()
            with self.assertRaises(PermissionError):
                apply(None, "abort", plan, "b" * 64)
        with (
            patch(
                "ops.release_action.journal",
                side_effect=["NOT_STARTED", "RECHECK_SMOKE_OR_ABORT"],
            ),
            patch("ops.release_action.transition") as submit,
        ):
            apply(None, "begin", plan, "b" * 64)
            submit.assert_called_once_with(
                None, "op", "R0009", "R0010", "b" * 64, "PREPARE", "a" * 64
            )

    def test_lost_request(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "credential").write_text("synthetic")
            with (
                patch("ops.protected.private", return_value=folder / "credential"),
                patch("ops.protected.post", side_effect=TimeoutError) as request,
            ):
                args = (
                    folder,
                    dict(role="consumer"),
                    dict(question="private"),
                    None,
                    1,
                    dict(release="R0009"),
                )
                with self.assertRaises(TimeoutError):
                    stage(*args)
                with self.assertRaises(FileExistsError):
                    stage(*args)
                self.assertEqual(request.call_count, 1)
                self.assertNotIn(b"private", next(folder.glob("*.start")).read_bytes())

    def test_delivery_requires_exact_job_set(self):
        repo = dict(private=True, full_name="a/b", id=12, owner=dict(id=45))
        run = dict(
            head_sha="d" * 40,
            head_branch="lab-production",
            path=".github/workflows/production.yml",
            run_attempt=1,
            event="workflow_dispatch",
            conclusion="success",
            repository=repo,
            head_repository=repo,
        )
        jobs = dict(
            total_count=2,
            jobs=[
                dict(name=k, conclusion="success")
                for k in ("candidate", "control-handoff")
            ],
        )

        def verify(records):
            return authorized_build(
                "a/b",
                "d" * 40,
                "2",
                "",
                get=Mock(
                    side_effect=[
                        Mock(status_code=200, json=lambda v=v: v) for v in records
                    ]
                ),
            )

        self.assertEqual(verify([repo, run, jobs])["repo"], 12)
        for r in (
            dict(run, head_sha="c" * 40),
            dict(run, event="pull_request"),
            dict(run, run_attempt=2),
            dict(run, head_repository=dict(id=23)),
        ):
            with self.assertRaises(PermissionError):
                verify([repo, r, jobs])
        with self.assertRaises(PermissionError):
            verify([repo, run, dict(jobs, jobs=jobs["jobs"][:1])])

    def test_wif_runtime_immutable_subject(self):
        e = dict(
            GITHUB_REPOSITORY="a/b",
            GITHUB_REPOSITORY_ID="11",
            GITHUB_REPOSITORY_OWNER_ID="12",
            GITHUB_SHA="a" * 40,
            EXPECTED_SHA="a" * 40,
            GITHUB_RUN_ID="1",
            GITHUB_RUN_NUMBER="2",
            GITHUB_RUN_ATTEMPT="1",
        )
        ref = "refs/heads/main"
        claims = dict(
            repository="a/b",
            repository_id="11",
            repository_owner_id="12",
            sha=e["GITHUB_SHA"],
            ref=ref,
            event_name="workflow_dispatch",
            repository_visibility="private",
            workflow_ref="a/b/.github/workflows/sync.yml@" + ref,
            iss="https://token.actions.githubusercontent.com",
            aud="oilgas-git-11",
            sub="repo:a@12/b@11:ref:" + ref,
            workflow_sha=e["GITHUB_SHA"],
            run_id="1",
            run_number="2",
            run_attempt="1",
            runner_environment="github-hosted",
        )
        dispatch(claims, e, "sync")
        for field in claims:
            with self.assertRaises(PermissionError):
                dispatch(dict(claims, **{field: "untrusted"}), e, "sync")
