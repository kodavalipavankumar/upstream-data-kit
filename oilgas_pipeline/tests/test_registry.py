import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase

from ai.control_plane.registry import Registry


class Route:
    serving = None
    fail = None

    def get(self):
        return self.serving

    def set(self, rid):
        self.serving = rid

    def smoke(self, rid):
        if self.fail == "crash":
            self.fail = None
            raise KeyboardInterrupt()
        return rid != self.fail


def release(rid):
    ns = "OILGAS_GOLD_DEV.AI_" + rid
    nodes = {}
    for kind, name, deps in [
        ("agent", "MASTER_ORCHESTRATOR", ["VOLVE_AGENT"]),
        ("agent", "VOLVE_AGENT", ["sv", "css", "skill"]),
        ("semantic", "sv", ["gold"]),
        ("index", "css", ["corpus"]),
        ("data", "gold", []),
        ("corpus", "corpus", []),
        ("skill", "skill", []),
    ]:
        nodes[ns + "." + name] = dict(
            kind=kind,
            version="VERSION$3",
            default="VERSION$3",
            definition=name + rid,
            grants=["read"],
            depends=[ns + "." + d for d in deps],
        )
    return dict(
        id=rid,
        namespace=ns,
        nodes=nodes,
        ready=True,
        sealed=True,
        source="gold" + rid,
        corpus="corpus" + rid,
        artifacts="package" + rid,
        documents=["doc" + rid],
    )


class Release(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.db"
        self.live = {r: release(r) for r in ("R0001", "R0002", "R0003")}
        self.cases = {"ratio": True, "security": True}
        self.route = Route()
        self.reg = Registry(
            self.path,
            self.live.__getitem__,
            self.route,
            lambda rid: self.cases,
            {"cases": list(self.cases)},
        )
        self.addCleanup(self.reg.db.close)
        for rid in self.live:
            self.reg.seal(rid, release(rid))
        self.reg.attest("R0001")
        self.reg.switch("start", None, "R0001")

    def test_rollback(self):
        self.reg.attest("R0002")
        self.reg.switch("second", "R0001", "R0002")
        self.reg.switch("second", "R0001", "R0002")
        self.reg.switch("back", "R0002", "R0001", True)
        self.assertEqual(self.route.get(), "R0001")
        self.reg.switch("again", "R0001", "R0002")
        self.reg.attest("R0003")
        self.reg.switch("third", "R0002", "R0003")
        self.reg.switch("restore", "R0003", "R0002", True)
        self.assertEqual(self.reg.active(), "R0002")
        self.reg.revoke("docR0001")
        with self.assertRaises(ValueError):
            self.reg.switch("unsafe", "R0002", "R0001", True)
        self.assertEqual(self.reg.retained(), set(self.live))
        self.reg.revoke("docR0002")
        self.assertIsNone(self.route.get())

    def test_failed_gate(self):
        for cases in [{"ratio": False, "security": True}, {"ratio": True}, {}]:
            self.cases = cases
            with self.assertRaises(ValueError):
                self.reg.attest("R0002")
        with self.assertRaises(ValueError):
            self.reg.switch("forged", "R0001", "R0002")

    def test_drift(self):
        self.reg.attest("R0002")
        for key, value in [
            ("ready", False),
            ("nodes", {}),
            ("sealed", False),
            ("corpus", "foreign"),
            ("artifacts", "modified"),
        ]:
            self.live["R0002"] = dict(release("R0002"), **{key: value})
            with self.assertRaises(ValueError):
                self.reg.switch("tamper", "R0001", "R0002")
            self.assertEqual(self.route.get(), "R0001")

    def test_interrupt(self):
        self.reg.attest("R0002")
        self.route.fail = "crash"
        with self.assertRaises(KeyboardInterrupt):
            self.reg.switch("break", "R0001", "R0002")
        self.assertEqual(self.route.get(), "R0002")
        self.assertEqual(self.reg.active(), "R0001")
        with self.assertRaises(ValueError):
            self.reg.switch("race", "R0001", "R0002")
        self.reg.recover()
        self.assertEqual(self.route.get(), "R0001")
        self.route.fail = "R0002"
        with self.assertRaises(ValueError):
            self.reg.switch("smoke", "R0001", "R0002")
        self.assertEqual(self.route.get(), "R0001")

    def test_concurrent(self):
        with sqlite3.connect(self.path, timeout=0) as other:
            other.execute("begin immediate")
            with self.assertRaises(sqlite3.OperationalError):
                self.reg.switch("race", "R0001", "R0002")
            other.rollback()
        other.close()
