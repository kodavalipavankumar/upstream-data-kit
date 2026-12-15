from unittest import TestCase
import duckdb
from ai.ci.semantic import Target, views, ROOT, JINJA
from ai.release.snapshot import fingerprints


class Semantic(TestCase):
    def test_release_bindings(self):
        for env in ("DEV", "PROD"):
            actual = views(Target(env, "R0002"))
            self.assertEqual(len(actual), 18)
            for obj in actual.values():
                self.assertTrue(obj["metrics"])
                self.assertTrue(
                    all(
                        x.startswith(f"OILGAS_GOLD_{env}.MART_R0002.")
                        for x in obj["depends"]
                    )
                )
                self.assertNotIn("{{", obj["ddl"])
                self.assertLess(
                    obj["ddl"].index("FACTS ("), obj["ddl"].index("DIMENSIONS (")
                )
                self.assertIn("AI_VERIFIED_QUERIES", obj["ddl"])
        with self.assertRaises(ValueError):
            Target("PROD", "R001;")

    def test_ratio(self):
        expr = views(Target("DEV", "R0001"))["SV01"]["metrics"]["period_water_cut"]
        with duckdb.connect() as c:
            query = f"select {expr} from (values (9,1),(0,90)) f(oil_sm3, water_sm3)"
            self.assertAlmostEqual(c.execute(query).fetchone()[0], 0.91)
            self.assertIsNone(
                c.execute(query.replace("(9,1),(0,90)", "(0,0)")).fetchone()[0]
            )

    def test_fingerprint(self):
        with duckdb.connect() as c:
            c.sql("create table f as select * from (values (1),(NULL),(1)) t(v)")
            c.sql("create table g as select * from f order by v nulls first")
            self.assertEqual(fingerprints(c, "main.f"), fingerprints(c, "main.g"))
            c.sql("insert into f values(NULL)")
            self.assertNotEqual(fingerprints(c, "main.f"), fingerprints(c, "main.g"))

    def test_treatment(self):
        root = ROOT / "dbt/models/cross_domain"

        def render(name):
            return JINJA.from_string((root / (name + ".sql")).read_text()).render(
                ref=lambda x: x, source=lambda a, b: b
            )

        with duckdb.connect() as c:
            c.sql(
                "create table hfts2__well as select 'A' well_id,'0012345678' api_10,'API:0012345678' well_key"
            )
            c.sql(
                "create table LAS_FILE as select well_id,api_10 api_number from hfts2__well"
            )
            c.sql(
                "create table fct_frac_stage as select well_key,well_id monitored_well,1 stage,date '2020-01-01' stage_date from hfts2__well"
            )
            c.sql("""create table fct_frac_job as select well_key, api_10, api_10 api_number, 'd' disclosure_id,
                     'x' operator_name,date '2019-12-31' job_start_date,date '2020-01-02' job_end_date,
                     'ok' date_quality, 100 total_base_water_volume_gal from hfts2__well""")
            c.sql(
                "create view bridge_hfts_fracfocus_well as "
                + render("bridge_hfts_fracfocus_well")
            )
            sql = (
                "select match_status,estimated_gal_per_mapped_stage from ("
                + render("agg_frac_job_stage")
                + ")"
            )
            self.assertEqual(c.sql(sql).fetchall(), [("MATCHED", 100)])
            for change, status in [
                ("delete from fct_frac_job", "UNMATCHED"),
                ("delete from fct_frac_stage", "INSUFFICIENT_EVIDENCE"),
                (
                    "insert into fct_frac_stage select * from fct_frac_stage",
                    "INSUFFICIENT_EVIDENCE",
                ),
                ("update fct_frac_stage set stage=0", "INSUFFICIENT_EVIDENCE"),
                ("update fct_frac_stage set stage_date=null", "INSUFFICIENT_EVIDENCE"),
                (
                    "update fct_frac_job set total_base_water_volume_gal=-1",
                    "INSUFFICIENT_EVIDENCE",
                ),
                (
                    "update fct_frac_stage set stage_date=date '2018-01-01'",
                    "OUT_OF_PERIOD",
                ),
                ("insert into LAS_FILE values('A','3212345678')", "AMBIGUOUS"),
                (
                    "insert into fct_frac_job select * replace ('d2' as disclosure_id) from fct_frac_job",
                    "AMBIGUOUS",
                ),
            ]:
                with self.subTest(change=change):
                    c.sql("begin")
                    c.sql(change)
                    rows = c.sql(sql).fetchall()
                    c.sql("rollback")
                    self.assertTrue(rows)
                    self.assertEqual(set(rows), {(status, None)})
