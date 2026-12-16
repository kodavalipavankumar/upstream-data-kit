"""Synthetic regression and reproducibility checks. No protected catalog or trial required."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import yaml

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ai.ci.semantic import Target
from ai.control_plane.blind import verify
from ai.ci.identity import validate as validate_identity
from ai.knowledge.catalog import Resolver, seed
from ai.knowledge.succession import (
    SOURCE,
    CORPUS,
    approved,
    ontology,
    validate_glossary,
)
from ai.orchestration.discovery import inventory, resolve, validate
from ai.release.archive import inspect, screen
from ai.release.package import package, write_bundle
from ai.release.snapshot import canonical, digest
from ops.metering import audit, performance
from ops.traces import scan_result

T = Target("PROD", "R0007")


class Replacement(unittest.TestCase):
    def test_approved(self):
        for target in (T, Target("DEV", "R0008")):
            terms = Resolver(target).terms
            self.assertEqual(set(terms), set(approved()))
            self.assertEqual(len(terms), 11)
            validate_glossary(list(terms.values()))
            self.assertEqual(len(ontology(target)["terms"]), 11)
            with self.assertRaises(PermissionError):
                validate_glossary([])
        values = seed("term")
        values[1]["units"] = "different"
        with patch(
            "ai.knowledge.catalog.seed",
            side_effect=lambda key: values if key == "term" else seed(key),
        ):
            with self.assertRaises(PermissionError):
                approved()
        with self.assertRaises(PermissionError):
            package(T, SOURCE, "2026-12-15", thin=False, corpus="f" * 64)

    def test_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp) / "a", Path(tmp) / "b"
            files, manifest = package(
                T, SOURCE, "2026-12-15", thin=False, corpus=CORPUS
            )
            self.assertFalse(any("evals/" in p for p in manifest["inputs"]))
            self.assertEqual(len([p for p in files if p.startswith("skills/")]), 17)
            for p, data in files.items():
                if p.startswith("agents/"):
                    spec = yaml.safe_load(data)
                    for s in spec["skills"]:
                        name = s["name"]
                        self.assertEqual(
                            s["source"]["path"],
                            "@" + T.db + ".OPS.SEALED_R0007/rendered/skills/" + name,
                        )
                        self.assertEqual(
                            manifest["inputs"]["ai/skills/" + name + "/SKILL.md"],
                            manifest["rendered"]["skills/" + name + "/SKILL.md"],
                        )
            for path in (left, right):
                write_bundle(path, files, manifest)
            self.assertEqual(inspect(left, manifest), inspect(right, manifest))
            (right / "release.zip").write_bytes(
                (right / "release.zip").read_bytes() + b"extra"
            )
            with self.assertRaises(ValueError):
                inspect(right, manifest)
            for path, body in (
                ("ai/evals/x.py", b"x"),
                ("reports/result.json", b"x"),
                ("good.txt", b'{"expected_answer":1}'),
                ("../x", b""),
                ("x.json", b"\0"),
            ):
                with self.assertRaises(ValueError):
                    screen(path, body)

    def test_modes(self):
        result = []
        for mode in ("manual", "sql", "dbt"):
            f, m = package(
                Target("DEV", "R0008"),
                SOURCE,
                "2026-12-15",
                corpus=CORPUS,
                thin=False,
                mode=mode,
            )
            result.append(m["graph"])
            self.assertEqual(
                sum(p.startswith("semantic/") for p in f), 0 if mode == "dbt" else 18
            )
        self.assertEqual(result[0], result[1])
        self.assertEqual(result[1], result[2])

    def test_catalog(self):
        manifest = dict(
            namespace=T.ai,
            release=T.release,
            versions={"HFTS2_AGENT": "VERSION$3", "FRACFOCUS_AGENT": "VERSION$2"},
            scopes=["structured"],
        )
        cat = inventory(T, manifest)
        value = dict(
            outputs=["SV09.mapped_stage_count", "SV06.valid_disclosures"],
            decision="execute",
            year="",
            well="",
            lateral="",
            day="",
            phrase="",
        )
        contracts, _, _, packet = resolve(None, T, manifest, value, "2026-12-15")
        self.assertEqual(set(contracts), set(manifest["versions"]))
        self.assertEqual(len(packet["bindings"]), 2)
        self.assertIn("MART_R0007", contracts["HFTS2_AGENT"].sql)
        for change in (
            dict(outputs=["SV01.total_oil_sm3"]),
            dict(year="2011"),
            dict(outputs=["SV09.mapped_stage_count"] * 2),
            dict(outputs=["SV08.disclosures"], sql="x"),
        ):
            with self.assertRaises((ValueError, PermissionError)):
                validate(dict(value, **change), cat)

    def test_blind(self):
        key = Ed25519PrivateKey.generate()
        case = digest("new case")
        request = "b" * 32
        lock = dict(
            case_root=digest([case]),
            count=1,
            frozen_at="2026-12-14T17:00:00+00:00",
            protocol="blind-v1",
        )
        report = dict(
            commitment=digest(lock),
            harness=digest("runner"),
            manifest=digest("seal"),
            executions=[
                dict(
                    request_id=request,
                    evidence=digest("readback"),
                    case_hash=case,
                    score="PASS",
                )
            ],
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        receipt = dict(
            public=key.public_key().public_bytes_raw().hex(),
            commitment=lock,
            signature=key.sign(canonical(lock)).hex(),
            validation=report,
            countersignature=key.sign(canonical(report)).hex(),
        )
        self.assertEqual(
            len(verify(receipt, digest("seal"), digest("runner"), set())), 64
        )
        for r, m, ids in (
            (None, digest("seal"), set()),
            (receipt, digest("seal"), {request}),
            (receipt, digest("other"), set()),
        ):
            with self.assertRaises(PermissionError):
                verify(r, m, digest("runner"), ids)

    def test_meter(self):
        def fragment(quantity):
            return {
                "call": {
                    "cortex_agents": {
                        "m": {"input": quantity, "cache_read_input": quantity}
                    }
                }
            }

        row = dict(
            request_id="p",
            parent_request_id=None,
            tokens_granular=[fragment(20), fragment(10)],
            credits_granular=[fragment(1)],
            token_credits=2,
        )
        result = audit([row])
        self.assertEqual(result["tokens"]["input"], 30)
        self.assertEqual(result["unreconciled"], 0)
        for rows in (
            [row, row],
            [dict(row, credits_granular=[])],
            [dict(row, parent_request_id="p")],
        ):
            with self.assertRaises(ValueError):
                audit(rows)
        self.assertIsNone(
            performance(
                [
                    dict(
                        request="a",
                        elapsed_ms=3,
                        tools=[],
                        model_calls=1,
                        credits=None,
                        outcome="PENDING",
                    )
                ]
            )["per_correct"]
        )

    def test_result_scan(self):
        run = Mock()
        cur = run.sql.return_value
        cur.description = [("COUNT",)]
        cur.sfqid = "readback"
        cur.fetchmany.return_value = [(63,)]
        self.assertEqual(scan_result(run, "a" * 36, ["COUNT"], [["63"]]), "readback")
        for rows in ([], [["64"]], [["63"], ["63"]]):
            with self.assertRaises(ValueError):
                scan_result(run, "a" * 36, ["COUNT"], rows)

    def test_claims(self):
        sha = "a" * 40
        env = dict(
            GITHUB_REPOSITORY="owner/project",
            GITHUB_REPOSITORY_ID="10",
            GITHUB_REPOSITORY_OWNER_ID="11",
            GITHUB_SHA=sha,
            REVIEWED_SHA=sha,
        )
        ref = "refs/heads/lab-production"
        claims = dict(
            sub="repo:owner/project:ref:" + ref,
            repository="owner/project",
            repository_id="10",
            repository_owner_id="11",
            sha=sha,
            ref=ref,
            event_name="workflow_dispatch",
            repository_visibility="private",
            workflow_ref="owner/project/.github/workflows/production.yml@" + ref,
            iss="https://token.actions.githubusercontent.com",
            aud="oilgas-prod-10",
        )
        validate_identity(claims, env, "production")
        for name in claims:
            with self.assertRaises(PermissionError):
                validate_identity(dict(claims, **{name: "wrong"}), env, "production")
