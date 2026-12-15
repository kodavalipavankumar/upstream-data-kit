import asyncio
from dataclasses import replace
from time import monotonic
from unittest import IsolatedAsyncioTestCase
from ai.orchestration.explicit import Evidence, answer, reconcile, Session, ALLOWED
from ai.ci.semantic import Target
from ai.knowledge.catalog import Resolver
from ai.release.snapshot import digest
from datetime import date
from ai.evals.integration import fixture_plan

PROXY = fixture_plan("FRACFOCUS_AGENT", "HFTS2_AGENT")


class Dag(IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = Target("DEV", "R0001")
        ns = self.target.ai
        self.manifest = dict(
            release="R0001",
            namespace=ns,
            data="d",
            corpus="c",
            versions={n: "VERSION$3" for n in ALLOWED},
        )
        self.job = Evidence(
            "R0001",
            "d",
            "c",
            ns + ".FRACFOCUS_AGENT",
            "VERSION$3",
            "q1",
            "water_gal",
            90,
            "US gal",
            "disclosure",
            "API:0012345678",
            ("2019-01-01", "2019-01-03"),
            ("job",),
            "complete",
            "measurement",
            filing="a",
        )
        self.stage = replace(
            self.job,
            agent=ns + ".HFTS2_AGENT",
            query="q2",
            metric="mapped_stage_count",
            value=3,
            unit="stages",
            grain="monitored well",
            sources=("map",),
        )
        self.match = dict(
            match_status="MATCHED",
            well_key=self.job.well,
            disclosure_id="a",
            mapped_stages=3,
            total_base_water_volume_gal=90,
        )
        self.observed = {"q1": self.job, "q2": self.stage}

    async def test_parallel(self):
        started = set()
        both = asyncio.Event()

        async def call(name, task, sub):
            started.add(name)
            if len(started) == 2:
                both.set()
            await both.wait()
            return self.job if name == "FRACFOCUS_AGENT" else self.stage

        result = await answer(
            "Water per stage?",
            self.manifest,
            ALLOWED,
            call,
            self.observed.get,
            bridge=lambda *args: self.match,
            timeout=0.5,
            planner=PROXY,
        )
        self.assertEqual(result["synthesis"]["estimate"], 30)
        self.assertEqual(result["calls"], 2)
        for key, val in [
            ("value", 0),
            ("well", "API:0000000000"),
            ("unit", "lb"),
            ("corpus", "other"),
            ("period", ("2001-01-01", "2001-01-02")),
        ]:
            with self.assertRaises(ValueError):
                reconcile(self.job, replace(self.stage, **{key: val}), self.match)

    async def test_partial(self):
        async def call(name, task, sub):
            if name == "HFTS2_AGENT":
                raise TimeoutError()
            return self.job

        result = await answer(
            "Water per stage?",
            self.manifest,
            ALLOWED,
            call,
            self.observed.get,
            planner=PROXY,
        )
        self.assertEqual(
            (result["status"], result["calls"], result["synthesis"]), ("PARTIAL", 3, {})
        )
        result = await answer(
            "Water per stage?",
            self.manifest,
            set(),
            call,
            self.observed.get,
            planner=PROXY,
        )
        self.assertEqual((result["status"], result["calls"]), ("DENIED", 0))

    async def test_order(self):
        packet = Resolver(self.target, lab=True).packet(
            ["reported NPT"], "drilling", {"structured"}, date(2026, 12, 14)
        )
        self.manifest["approved_packets"] = {digest(packet)}
        inputs = []

        async def call(name, task, sub):
            inputs.append(task)
            e = replace(
                self.job,
                agent=self.target.ai + "." + name,
                query=name,
                metric="reported_interruption_hours",
                claim="observation" if name == "DOCUMENTS_AGENT" else "measurement",
            )
            self.observed[name] = e
            return e

        r = await answer(
            "Explain reported NPT",
            self.manifest,
            ALLOWED,
            call,
            self.observed.get,
            packet=packet,
            planner=fixture_plan("VOLVE_AGENT", "DOCUMENTS_AGENT"),
        )
        self.assertEqual(r["status"], "OK")
        self.assertIn("reported_interruption_hours", inputs[0])
        self.assertIn(self.job.well, inputs[1])
        r = await answer(
            "Volve oil production",
            self.manifest,
            ALLOWED,
            call,
            self.observed.get,
            planner=fixture_plan("VOLVE_AGENT"),
        )
        self.assertEqual(r["calls"], 1)
        self.assertNotIn("context", inputs[-1])
        self.assertEqual(
            (
                await answer(
                    "NPT?",
                    self.manifest,
                    ALLOWED,
                    call,
                    self.observed.get,
                    planner=fixture_plan(),
                )
            )["status"],
            "AMBIGUOUS",
        )

    async def test_malformed(self):
        for bad in [
            None,
            self.job,
            replace(self.stage, value=99),
            replace(self.stage, release="R0002"),
        ]:

            async def call(*args):
                return bad

            result = await answer(
                "stage",
                self.manifest,
                ALLOWED,
                call,
                self.observed.get,
                planner=fixture_plan("HFTS2_AGENT"),
            )
            self.assertEqual(result["status"], "ERROR")
            self.assertFalse(result["evidence"])

    async def test_wrong_authority(self):
        for name, question in [
            ("KNOWLEDGE_AGENT", "What is TVD?"),
            ("DOCUMENTS_AGENT", "Quote the Volve report."),
        ]:
            fake = replace(self.job, agent=self.target.ai + "." + name)

            async def call(*args):
                return fake

            r = await answer(
                question,
                self.manifest,
                ALLOWED,
                call,
                lambda query: fake,
                planner=fixture_plan(name),
            )
            self.assertEqual(r["status"], "ERROR")
            self.assertFalse(r["evidence"])

    async def test_duplicate_and_trace(self):
        async def call(name, *args):
            m = self.job if name == "FRACFOCUS_AGENT" else self.stage
            self.last = replace(m, query="repeat")
            return self.last

        r = await answer(
            "Water per stage",
            self.manifest,
            ALLOWED,
            call,
            lambda q: self.last,
            planner=PROXY,
        )
        self.assertEqual(r["status"], "PARTIAL")
        self.assertEqual(len(r["evidence"]), 1)
        self.assertEqual(r["synthesis"], {})
        for entry in r["trace"]:
            self.assertIsNone(entry["credits"])
            self.assertNotIn("sources", entry)
            self.assertNotIn("Water per stage", str(entry))

    async def test_session(self):
        sess = Session(1, 2, "alice", "DEV", "R0001", monotonic() + 10)
        sess.check("alice", self.target, True)
        for params in [
            ("bob", self.target, True),
            ("alice", Target("DEV", "R0002"), True),
            ("alice", self.target, False),
        ]:
            with self.assertRaises(PermissionError):
                sess.check(*params)
