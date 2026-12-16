"""Offline contracts for the frozen DEV execution CLI. No retraining or live requests."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ai.ci.semantic import Target
from ai.evals import runtime
from ai.knowledge.authorization import ontology
from ai.orchestration.capabilities import build
from ai.orchestration.intent import glossary
from ai.release.snapshot import digest
from ops import comparisons


class Comparisons(unittest.TestCase):
    def test_membership_and_arms(self):
        all_jobs = list(runtime.matrix())
        cases = {
            j["case"]
            for j in all_jobs
            if j["topology"] != "router" or j["experiment"] != "E5"
        }
        optimized = [j for j in all_jobs if j["case"] in cases]
        with patch("ops.comparisons.frozen", return_value=optimized) as loader:
            assignments = comparisons.assignments(Path("synthetic"))
            loader.assert_called_once_with(Path("synthetic"), "comparison")
            self.assertEqual(len(assignments), 104)
            self.assertEqual(
                {comparisons.arm(j) for j in assignments}, set(comparisons.ARMS)
            )
            self.assertEqual(sum(j["topology"] == "explicit" for j in assignments), 11)
            loader.return_value = optimized[:-1] + [optimized[0]]
            with self.assertRaises(PermissionError):
                comparisons.assignments(Path("synthetic"))

    def test_cipher_and_replay_binding(self):
        cipher = AESGCM(AESGCM.generate_key(bit_length=256))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.bin"
            payload = {"body": "purely synthetic response"}
            comparisons.encrypt(cipher, path, payload, "first")
            self.assertNotIn(payload["body"].encode(), path.read_bytes())
            self.assertEqual(comparisons.decrypt(cipher, path, "first"), payload)
            with self.assertRaises(InvalidTag):
                comparisons.decrypt(cipher, path, "wrong")
            with self.assertRaises(FileExistsError):
                comparisons.encrypt(cipher, path, payload, "first")

    def test_pins_and_route_binding(self):
        t = Target("DEV", "R0030")
        obj = dict(name="VERSION$2", is_default=True, agent_spec="tools: []")
        r = SimpleNamespace(rows=lambda _: [obj])
        pins = comparisons.defaults(r, t, {"E5_VOLVE_AGENT": "tools: []"})
        job = dict(
            experiment="E5", model_slot="baseline", role="consumer", topology="direct"
        )
        cfg = dict(
            release=t.release,
            source=digest("data"),
            corpus=digest("docs"),
            commit="a" * 40,
        )
        build_ids = dict(serving=digest("app"), harness=digest("grade"))
        scope = comparisons.scope_for(job, cfg, pins, digest("rights"), build_ids)
        self.assertEqual(
            runtime.agent_name(job, scope, dict(routes=["VOLVE"])), "E5_VOLVE_AGENT"
        )
        self.assertEqual(scope["versions"]["VOLVE_AGENT"], "VERSION$2")
        with self.assertRaises(PermissionError):
            comparisons.scope_for(
                dict(job, experiment="E1"), cfg, pins, digest("rights"), build_ids
            )
        with self.assertRaises(PermissionError):
            comparisons.defaults(r, t, {"E5_VOLVE_AGENT": "tools: [unexpected]"})

    def test_unsealed_ontology(self):
        t = Target("DEV", "R0030")
        day = date(2026, 12, 15)
        mapping = ontology(t, ["oil"], day)
        m = dict(
            ontology=mapping,
            candidate=dict(rendered={"knowledge/ontology.json": digest(mapping)}),
            capabilities=build(t),
            scopes=["structured"],
        )
        engine = SimpleNamespace(t=t, m=m)
        routes = {"a": dict(resource="SV01", kind="measurement")}
        self.assertEqual(set(glossary(engine, day, routes)), {"oil"})
        mapping["terms"][0]["field"] = "unsafe"
        with self.assertRaises(PermissionError):
            glossary(engine, day, routes)
