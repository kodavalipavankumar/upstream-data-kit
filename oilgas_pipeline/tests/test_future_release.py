"""Synthetic approval and release regressions. Never supply a real key or corpus."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai.ci.semantic import Target
from ai.knowledge.authorization import (
    for_manifest,
    from_environment,
    future,
    prepare,
    validate_glossary,
    verify,
)
from ai.knowledge.catalog import Resolver
from ai.release.archive import inspect
from ai.release.closure import order
from ai.release.package import package, write_bundle
from ai.release.snapshot import canonical, digest
from ops.custody import handoff


def synthetic(target):
    docs, decisions = [], {}
    for scope in ("operations", "knowledge", "completions"):
        doc = scope + "-report"
        content = digest(doc)
        title = "Synthetic " + scope
        docs.append(
            dict(
                doc=doc,
                revision=doc + "-r2",
                content_hash=content,
                address=content + "/" + doc + ".txt",
                domain="lab",
                title=title if scope == "knowledge" else None,
                scope=scope,
            )
        )
        decisions[doc] = dict(
            status="APPROVED",
            reviewer="private-tester",
            title=title,
            publisher="synthetic",
            license="synthetic",
            reason="test-only",
            effective="2026-12-15",
        )
    return dict(
        environment=target.env,
        release=target.release,
        owner="synthetic-only",
        source="a" * 64,
        commit="b" * 40,
        as_of="2026-12-15",
        expires="2099-01-01",
        documents=docs,
        decisions=decisions,
        term_ids=["period", "water_cut"],
    )


def signed(inputs):
    statement = prepare(**inputs)
    key = Ed25519PrivateKey.generate()
    envelope = dict(statement=statement, signature=key.sign(canonical(statement)).hex())
    args = dict(
        commit=statement["commit"],
        source=statement["source"],
        corpus=statement["corpus"],
        as_of=statement["as_of"],
    )
    env = dict(
        OILGAS_REVIEW_JSON=canonical(envelope).decode(),
        OILGAS_REVIEW_FILE="",
        OILGAS_REVIEW_KEY=key.public_key().public_bytes_raw().hex(),
        OILGAS_REVIEW_DIGEST=digest(envelope),
    )
    return args, env


class FutureRelease(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.target = Target("PROD", "R0123")
        cls.inputs = synthetic(cls.target)
        cls.args, cls.env = signed(cls.inputs)

    def test_exact_signature_and_revocation(self):
        env, t, args = self.env, self.target, self.args
        owner, policy = from_environment(t, env=env, **args)
        self.assertEqual(policy["authority"], env["OILGAS_REVIEW_DIGEST"])
        self.assertNotIn(b"private-tester", canonical(policy))
        self.assertEqual(
            prepare(
                **dict(self.inputs, documents=list(reversed(self.inputs["documents"])))
            ),
            owner,
        )
        for params in (
            dict(commit="f" * 40),
            dict(source="1" * 64),
            dict(as_of="2026-12-16"),
            dict(corpus="d" * 64),
        ):
            with self.assertRaises(PermissionError):
                from_environment(t, env=env, **dict(args, **params))
        for target in (Target("DEV", t.release), Target("PROD", "R0124")):
            with self.assertRaises(PermissionError):
                from_environment(target, env=env, **args)
        for change in (
            dict(OILGAS_REVIEW_KEY="0" * 64),
            dict(OILGAS_REVIEW_DIGEST=""),
            dict(OILGAS_REVIEW_JSON=""),
            dict(OILGAS_REVIEW_FILE="ambiguous"),
        ):
            with self.assertRaises(PermissionError):
                from_environment(t, env=dict(env, **change), **args)
        altered = json.loads(env["OILGAS_REVIEW_JSON"])
        altered["statement"]["ontology"]["terms"][0]["revision"] = "200"
        with self.assertRaises(PermissionError):
            verify(altered, env["OILGAS_REVIEW_KEY"], digest(altered), t, **args)

    def test_scope_and_expiry(self):
        for rid in ("R0001", "R0002", "R0007", "R0008", "R00123"):
            with self.assertRaises(PermissionError):
                future(Target("PROD", rid))
        with self.assertRaises(PermissionError):
            prepare(**dict(self.inputs, term_ids=["well"]))
        with self.assertRaises(ValueError):
            prepare(**dict(self.inputs, term_ids=["period", "period"]))
        for change in (
            dict(status="WITHDRAWN"),
            dict(effective="2026-12-16"),
            dict(license=""),
        ):
            inputs = deepcopy(self.inputs)
            inputs["decisions"]["knowledge-report"].update(change)
            with self.assertRaises(PermissionError):
                prepare(**inputs)
        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
        if yesterday >= date(2026, 12, 15):
            args, env = signed(dict(self.inputs, expires=yesterday.isoformat()))
            with self.assertRaises(PermissionError):
                from_environment(self.target, env=env, **args)

    def test_frozen_ontology(self):
        mapping = prepare(**self.inputs)["ontology"]
        self.assertEqual(
            set(Resolver(self.target, ontology=mapping).terms), {"period", "water_cut"}
        )
        rows = [
            {
                k: v
                for k, v in row.items()
                if k not in ("semantic_view", "physical_sources", "content_hash")
            }
            for row in mapping["terms"]
        ]
        validate_glossary(rows, mapping)
        rows[0]["field"] = "wrong"
        with self.assertRaises(PermissionError):
            validate_glossary(rows, mapping)
        mapping["terms"][0]["semantic_view"] = "OTHER"
        with self.assertRaises(PermissionError):
            Resolver(self.target, ontology=mapping)

    @patch("ai.release.package.checkout")
    def test_immutable_archive(self, checkout):
        from ai.release.package import ROOT, sources
        from ai.release.snapshot import sha

        args = dict(self.args)
        snapshot = args.pop("source")
        with patch.dict(os.environ, self.env), TemporaryDirectory() as tmp:
            # Use an isolated source tree so an unrelated workspace save cannot
            # race packaging. Explicitly mutate that tree after the first read.
            pinned = Path(tmp) / "pinned"
            inputs = {}
            for path in sources():
                dest = pinned / path
                dest.parent.mkdir(exist_ok=True, parents=True)
                dest.write_bytes((ROOT / path).read_bytes())
                inputs[path] = sha(dest)
            self.enterContext(patch("ai.release.archive.ROOT", pinned))
            self.enterContext(patch("ai.release.package.sources", return_value=inputs))
            files, manifest = package(self.target, snapshot, thin=False, **args)
            checkout.assert_called_once_with(args["commit"])
            self.assertEqual(for_manifest(manifest), prepare(**self.inputs))
            from ai.knowledge.authorization import export

            text = export(manifest)
            self.assertIn(self.target.ai.encode(), text)
            self.assertIn(
                manifest["rendered"]["knowledge/ontology.json"].encode(), text
            )
            self.assertNotIn(b"private-tester", text)
            self.assertEqual(
                manifest["config"]["approved_terms"], ["period", "water_cut"]
            )
            self.assertEqual(
                manifest["config"]["capability_digest"],
                manifest["rendered"]["knowledge/capabilities.json"],
            )
            self.assertIn(
                "SEALED_R0123", files["agents/master_orchestrator/agent_spec.yaml"]
            )
            self.assertIn("ai/orchestration/semantics.yaml", manifest["inputs"])
            dest = Path(tmp) / "archive"
            write_bundle(dest, files, manifest)
            self.assertEqual(inspect(dest, manifest)["release"], "R0123")
            self.assertNotIn(b"private-tester", (dest / "release.zip").read_bytes())
            with self.assertRaises(FileExistsError):
                write_bundle(dest, files, manifest)
            (pinned / "ai/orchestration/semantics.yaml").write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "unstable member"):
                inspect(dest, manifest)
            changed = deepcopy(manifest)
            changed["config"]["review_digest"] = "b" * 64
            with self.assertRaises(PermissionError):
                for_manifest(changed)

    def test_reusable_custody_plan(self):
        t = self.target
        stage = t.db + ".OPS.SEALED_" + t.release
        inventory = {
            t.ai + ".A": "CORTEX_AGENT",
            t.schema("MART") + ".EXAMPLE": "TABLE",
        }
        dependencies = {name: [] for name in inventory}
        g = dict(
            environment=t.env,
            release=t.release,
            order=order(dependencies),
            dependencies=dependencies,
            inventory=inventory,
            review_digest="c" * 64,
            config=dict(review_digest="c" * 64),
            commit="a" * 40,
            build="b" * 64,
        )

        def grant(name, kind):
            return dict(granted_on=kind, name=name, privilege="OWNERSHIP")

        builder = [grant(name, kind) for name, kind in inventory.items()]
        owner = [grant(stage, "STAGE")]
        self.assertEqual(len(handoff(g, builder, owner)), 4)
        with self.assertRaises(ValueError):
            handoff(g, builder[:1], owner)
        with self.assertRaises(ValueError):
            handoff(g, [builder[0], dict(builder[1], granted_on="VIEW")], owner)
