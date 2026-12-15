"""Regression tests for the control job, Azure boundary and anchored evidence. No network."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import yaml
from ai.ci.semantic import Target, ROOT
from ai.ci.candidate import server_key
from ai.orchestration.contracts import mapped_water, production
from ai.control_plane.evidence import validate_smoke
from ai.evals.runtime import catalog
from ai.release.delivery import Candidate
from ai.knowledge.citations import check
from hashlib import sha256


class Boundaries(TestCase):
    def test_dataset_and_complete_query_examples(self):
        from ai.ci.render import custom, read
        from ai.ci.full import verified_queries

        t = Target("DEV", "R0005")
        config = read("tools/registry.yaml")["resolve_well_id"]
        sql = custom(t, "resolve_well_id", config)
        self.assertIn(
            ":domain not in ('volve','hfts2','fracfocus','nlog','ut_gom2')", sql
        )
        with self.assertRaises(ValueError):
            custom(t, "resolve_well_id", dict(config, datasets=["volve'"]))
        queries = verified_queries(t)
        self.assertEqual(len(queries), 23)
        self.assertIn("f.produced_record_share", queries["SV08_2"])
        self.assertIn("ORDER BY period_water_cut", queries["SV01_2"])
        self.assertIn("w.hfts_well_id", queries["SV07"])
        self.assertIn("ingredient_records > 0", queries["SV07"])

    def test_source_share_precision_and_coverage(self):
        import duckdb
        from ai.ci.semantic import views

        expr = views(Target("DEV", "R0006"))["SV08"]["metrics"]["produced_record_share"]
        self.assertIn("as double)/nullif", expr)
        with duckdb.connect() as conn:
            conn.execute("create table f(date_quality varchar, water_source varchar)")
            query = "select " + expr + " from f"
            conn.execute(
                "insert into f values ('ok',null),('ok','  '),('invalid','produced')"
            )
            self.assertIsNone(conn.execute(query).fetchone()[0])
            conn.execute(
                "insert into f values ('ok','Produced'),('ok','fresh'),('ok','other')"
            )
            self.assertAlmostEqual(conn.execute(query).fetchone()[0], 1 / 3, places=12)

    def test_immutable_subject(self):
        from ops.account import identity

        claim = identity("team/example", "246", "candidate", owner_id="135")[0]
        self.assertIn(
            "SUBJECT='repo:team@135/example@246:ref:refs/heads/lab-candidate'", claim
        )
        self.assertIn("OIDC_AUDIENCE_LIST=('oilgas-dev-246')", claim)
        with self.assertRaises(ValueError):
            identity("team/example", "246", "candidate", owner_id="135'")
        self.assertNotIn("repo:team/example:ref:", claim)

    def test_azure(self):
        for name in ("validate", "dev"):
            cfg = yaml.safe_load(
                (ROOT.parent / f"pipelines/azure-{name}.yml").read_text()
            )
            self.assertNotIn("vmImage", cfg["pool"])
            if name == "validate":
                self.assertNotIn("DownloadSecureFile", str(cfg))
        with TemporaryDirectory() as d:
            p = Path(d) / "temp.p8"
            p.touch()
            data = dict(
                BUILD_SOURCEBRANCH="refs/heads/main",
                TF_BUILD="True",
                BUILD_REASON="Manual",
                REVIEWED_SHA="a" * 40,
                BUILD_SOURCEVERSION="a" * 40,
                OILGAS_KEY_PASSPHRASE="dummy",
                OILGAS_SECURE_FILE=str(p),
                AGENT_TEMPDIRECTORY=d,
            )
            self.assertEqual(server_key(data), str(p.resolve()))
            for k, v in (
                ("BUILD_REASON", "PullRequest"),
                ("GITHUB_ACTIONS", "true"),
                ("REVIEWED_SHA", "b" * 40),
                ("OILGAS_KEY_PASSPHRASE", ""),
            ):
                with self.assertRaises(PermissionError):
                    server_key({**data, k: v})

    def test_control_smoke(self):
        cases = catalog()[1]["post_promote"]
        scores = {
            k: dict(
                case=k,
                score="PASS",
                manifest="m",
                operation="a",
                request_id=k,
                evidence="a" * 64,
            )
            for k in cases
        }
        validate_smoke("a", "m", scores)
        a, b = cases[:2]
        for field, v in (
            ("case", b),
            ("manifest", "wrong"),
            ("score", "UNKNOWN"),
            ("request_id", b),
            ("evidence", "x"),
            ("operation", "b"),
        ):
            with self.assertRaises(ValueError):
                validate_smoke("a", "m", {**scores, a: {**scores[a], field: v}})

    def test_snapshot_recovery(self):
        c = Candidate.__new__(Candidate)
        c.t = Target("DEV", "R0004")
        c.manifest = {"inputs": {"a": "1"}, "rendered": {"b": "2"}}
        c.journal = Mock()
        c.journal.stat.return_value.st_size = 0
        c.cur = Mock()
        c.stage = "@OILGAS_GOLD_DEV.OPS.WORK_R0004"
        c.run = Mock()
        c.staged = False
        with patch("ai.release.delivery.readback") as read:
            c.run.return_value.fetchall.return_value = ["1", "2", "x"]
            with self.assertRaises(ValueError):
                c.verify_snapshot()
            self.assertFalse(c.staged)
            c.run.return_value.fetchall.return_value = ["1", "2"]
            c.verify_snapshot()
            self.assertTrue(c.staged)
            self.assertEqual(read.call_count, 4)
            with self.assertRaises(PermissionError):
                c.verify_snapshot()

    def test_proxy_inputs(self):
        run = Mock(cur=SimpleNamespace(sfqid="q"))
        t = Target("DEV", "R0004")
        with self.assertRaises(ValueError):
            mapped_water(run, t, "B2H'")
        with self.assertRaises(ValueError):
            production(t, True)
        row = dict(
            well_key="API:1234567890",
            disclosure_id="d",
            job_start_date="2019-01-01",
            job_end_date="2019-01-08",
            first_day="2019-01-04",
            last_day="2019-01-05",
            hfts_well_id="A",
        )
        with patch(
            "ops.session.records",
            side_effect=[[row, row], [row], [dict(row, disclosure_id="other")]],
        ):
            with self.assertRaises(ValueError):
                mapped_water(run, t, "A")
            contracts, bridge, _ = mapped_water(run, t, "A")
            self.assertEqual(
                dict(contracts["FRACFOCUS_AGENT"].identity)["DISCLOSURE_ID"], "d"
            )
            with self.assertRaises(ValueError):
                bridge(row["well_key"], "d")

    def test_text_position(self):
        raw = b"First\r\nSecond"
        text = "First\nSecond"
        h = sha256(raw).hexdigest()

        def probe(loc):
            chunk = sha256(("v1|" + loc + "|0|" + text).encode()).hexdigest()
            row = dict(
                doc_id="dictionary",
                title="Definitions",
                revision_id="v1",
                release_id="R0004",
                status="APPROVED",
                scope_name="completions",
                chunk_id=chunk,
                chunk_index=0,
                content_hash=h,
                location=loc,
                chunk_text=text,
            )
            label = f"Definitions | document=dictionary | revision=v1 | location={loc} | sha256={h} | chunk={chunk}"
            hit = dict(id="1", doc_id="dictionary", doc_title=label, text=text)
            answer = dict(
                status="completed",
                content=[
                    dict(
                        type="tool_result",
                        tool_result=dict(
                            status="success",
                            content=[dict(json=dict(search_results=[hit]))],
                        ),
                    ),
                    dict(
                        type="text",
                        text="Second",
                        annotations=[
                            dict(
                                type="cortex_search_citation",
                                index=6,
                                search_result_id="1",
                                **hit,
                            )
                        ],
                    ),
                ],
            )
            return check(
                answer,
                [row],
                lambda _: raw,
                release="R0004",
                scopes={"completions"},
                revoked=set(),
                support={(chunk, "Second")},
            )

        self.assertEqual(len(probe("normalized lines 1-2")), 1)
        for bad in ("whole file", "normalized lines 2-3"):
            with self.assertRaises(ValueError):
                probe(bad)
