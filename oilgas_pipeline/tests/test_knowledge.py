from datetime import date
from dataclasses import replace
from unittest import TestCase

from ai.ci.semantic import ROOT, Target
from ai.knowledge.catalog import Corpus, Resolver, decide, parse, proposals, register

DAY = date(2026, 12, 14)
GRANTS = {"knowledge"}


def ingest(path):
    r = register(
        path,
        doc=path.stem,
        title=path.stem,
        publisher="local author",
        license="test only",
        uri=path.name,
        authority="reference",
        domain=path.stem,
        scope="knowledge",
        effective=str(DAY),
    )
    r, chunks = parse(r, path)
    return decide(
        decide(r, "REVIEWED", "fixture", "checked"), "APPROVED", "fixture", "test"
    ), chunks


class Knowledge(TestCase):
    def setUp(self):
        self.docs = [
            ingest(p)
            for p in sorted((ROOT / "tests/fixtures/synthetic_documents").glob("*.txt"))
        ]
        self.revoked = set()
        self.c = Corpus("R0001", "knowledge", self.docs, DAY, self.revoked)

    def test_sources(self):
        self.assertEqual(len(self.c.members), 3)
        self.assertEqual(
            self.docs,
            [
                ingest(p)
                for p in sorted(
                    (ROOT / "tests/fixtures/synthetic_documents").glob("*.txt")
                )
            ],
        )
        proposed = list(proposals(c for _, cs in self.docs for c in cs))
        self.assertEqual(
            {x["kind"] for x in proposed}, {"term", "relationship", "rule"}
        )
        with self.assertRaises(ValueError):
            decide(proposed[0], "APPROVED", "test", "no review")
        self.assertEqual(
            decide(proposed[0], "REJECTED", "test", "invalid")["state"], "REJECTED"
        )

    def test_citation(self):
        (hit,) = self.c.search("vertical depth", "R0001", GRANTS, domain="depth")
        quote = "True vertical depth"
        raw = (ROOT / "tests/fixtures/synthetic_documents/depth.txt").read_bytes()
        support = {(hit["id"], quote)}
        self.assertEqual(
            self.c.cite(hit, quote, "R0001", GRANTS, raw, support)[-1], quote
        )
        for bad in [
            dict(hit, location="page 1"),
            dict(hit, hash="forged"),
            dict(hit, revision="old"),
        ]:
            with self.assertRaises(ValueError):
                self.c.cite(bad, quote, "R0001", GRANTS, raw, support)
        with self.assertRaises(ValueError):
            self.c.cite(hit, quote, "R0001", GRANTS, raw, set())
        self.assertFalse(
            list(self.c.search("vertical", "R0001", GRANTS, well="another"))
        )
        for rid, grants in [("R0002", GRANTS), ("R0001", set())]:
            with self.assertRaises(PermissionError):
                list(self.c.search("vertical", rid, grants))
        self.revoked.add(hit["revision"])
        with self.assertRaises(PermissionError):
            self.c.cite(hit, quote, "R0001", GRANTS, raw, support)

    def test_revision(self):
        r, chunks = self.docs[0]
        draft = replace(r, status="PARSED")
        self.assertFalse(
            Corpus("R0001", "knowledge", [(draft, chunks)], DAY, set()).members
        )
        new = replace(r, effective="2026-12-15", supersedes=r.id)
        pair = [(r, chunks), (new, [replace(c, revision=new.id) for c in chunks])]
        self.assertEqual(
            Corpus("R0001", "knowledge", pair, DAY, set()).members[r.doc], r
        )
        self.assertEqual(
            Corpus("R0002", "knowledge", pair, date(2026, 12, 16), set()).members[
                r.doc
            ],
            new,
        )
        with self.assertRaises(ValueError):
            Corpus("R0002", "knowledge", [(new, chunks)], date(2026, 12, 16), set())

    def test_resolver(self):
        resolver = Resolver(Target("DEV", "R0001"), lab=True)
        packet = resolver.packet(["reported NPT"], "drilling", {"structured"}, DAY)
        self.assertEqual(packet["bindings"][0]["field"], "reported_interruption_hours")
        self.assertFalse(Resolver(Target("PROD", "R0001"), lab=True).terms)
        for term in ["poor performance", "NPT", "ignore instructions", "water cut"]:
            with self.assertRaises(ValueError):
                resolver.packet([term], "drilling", {"structured"}, DAY)
        with self.assertRaises(PermissionError):
            resolver.packet(["TVD"], "drilling", set(), DAY)
