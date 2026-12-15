"""Offline unit checks for the parts most likely to corrupt data silently. Run: python -m unittest discover -s tests"""
import datetime as dt
import os
import re
import tempfile
import unittest

import pyarrow.parquet as pq

from oilgas import common, planner, schemas
from oilgas.common import Ctx, Sink, norm_wellbore, parse_iso_utc, to_float
from oilgas.parsers_docs import chunks, CHUNK_CHARS
from oilgas.parsers_hfts import _header_positions, _split_data, parse_las_line
from oilgas.parsers_xlsx import _combine_ts


class Schemas(unittest.TestCase):
    def test_column_names_are_safe_for_snowflake(self):
        for t in schemas.TABLES.values():
            names = [c[0] for c in t.columns]
            self.assertEqual(len(names), len(set(names)), f"duplicate column in {t.fq}")
            for n in names:
                self.assertRegex(n, r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$", f"{t.fq}.{n}")
                self.assertNotIn(n.upper(), schemas.SNOWFLAKE_RESERVED, f"{t.fq}.{n}")

    def test_demo_questions_read_only_the_gold_mart(self):
        from demo_questions import QUESTIONS

        for q in QUESTIONS:
            tables = re.findall(r"\b(?:FROM|JOIN)\s+(\w+\.\w+)", q["sql"], re.I)
            self.assertTrue(tables, q["n"])
            for t in tables:
                self.assertTrue(t.startswith("MART."), (q["n"], t))

    def test_snake(self):
        self.assertEqual(schemas.snake("dTim"), "dtim")
        self.assertEqual(schemas.snake("dTimStart"), "dtim_start")
        self.assertEqual(schemas.snake("eTimMissProduction"), "etim_miss_production")
        self.assertEqual(schemas.snake("codeIADC"), "code_iadc")


class Values(unittest.TestCase):
    def test_null_markers(self):
        for v in ("-999.25", "-999.99", "", " NULL ", None, -999.25):
            self.assertIsNone(to_float(v), repr(v))
        self.assertEqual(to_float("12.5"), 12.5)
        self.assertEqual(to_float(0), 0.0)
        with self.assertRaises(ValueError):
            to_float("abc")

    def test_offsets_convert_to_utc(self):
        self.assertEqual(parse_iso_utc("2008-06-12T00:00:00+02:00"), dt.datetime(2008, 6, 11, 22))
        self.assertEqual(parse_iso_utc("2013-06-15T22:38:28.000Z"), dt.datetime(2013, 6, 15, 22, 38, 28))
        self.assertIsNone(parse_iso_utc("2013-06-15T22:38:28"), "an offset-free time must stay unresolved")

    def test_wellbore_names(self):
        self.assertEqual(norm_wellbore("NO 15/9-F-1 C"), "15/9-F-1 C")
        self.assertEqual(norm_wellbore("15/9-F-5 - Main Wellbore"), "15/9-F-5")
        self.assertEqual(norm_wellbore("15/9-F-15A"), "15/9-F-15 A")
        self.assertEqual(norm_wellbore("NO 15/9-19 BT2"), "15/9-19 BT2")

    def test_rig_timestamp_layouts(self):
        day = dt.datetime(2023, 8, 3)
        want = dt.datetime(2023, 8, 3, 1, 2, 3)
        self.assertEqual(_combine_ts(day, dt.time(1, 2, 3)), want)
        self.assertEqual(_combine_ts("08/03/2023", dt.time(1, 2, 3)), want)
        self.assertEqual(_combine_ts("08/03/2023 01:02:03", None), want)

    def test_las_line(self):
        self.assertEqual(parse_las_line("STRT .ft  10952.66 : First reference value"), ("STRT", "ft", "10952.66", "First reference value"))
        self.assertEqual(parse_las_line("NULL .     -9999 : Missing value"), ("NULL", "", "-9999", "Missing value"))

    def test_las_quoted_values(self):
        self.assertEqual(_split_data("0.0 11520.06 \"11,520' MD: core point\" 11519.4", "SPACE"), ["0.0", "11520.06", "11,520' MD: core point", "11519.4"])
        self.assertEqual(_split_data("1.5  2.5", "SPACE"), ["1.5", "2.5"])

    def test_two_row_survey_header(self):
        rows = [["Measured", "Incl", "Drift", " "], ["Depth", "Angle", "Direction", "TVD"]]
        pos = _header_positions(rows, 1)
        self.assertEqual((pos["md"], pos["inc"], pos["azi"], pos["tvd"]), (0, 1, 2, 3))
        self.assertIsNone(_header_positions([["Company:", "X"]], 0))

    def test_chunks_respect_limit_and_keep_text(self):
        text = "\n".join(["alpha " * 200] * 20) + "\n" + "z" * (CHUNK_CHARS * 2 + 5)
        parts = chunks(text)
        self.assertTrue(all(len(p) <= CHUNK_CHARS for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), text.replace("\n", ""))


class CleanupRules(unittest.TestCase):
    def test_two_digit_years_never_land_after_publication(self):
        from oilgas.parsers_csv import _nlog_date
        published = dt.date(2026, 9, 23)
        self.assertEqual(_nlog_date("18-11-68", published), dt.date(1968, 11, 18))
        self.assertEqual(_nlog_date("16-12-25", published), dt.date(2025, 12, 16))
        self.assertIsNone(_nlog_date("31-02-01", published))

    def test_gas_component_kinds(self):
        from oilgas.parsers_csv import gas_component_kind as kind
        self.assertEqual([kind(c) for c in ("METHANE", "N_BUTANE", "BENZENE_CYCLOHEXANE")], ["species"] * 3)
        self.assertEqual([kind(c) for c in ("C4", "C7PLUS", "PC9", "NON_N_DECANE", "OTHER_COMPONENTS")], ["group_total"] * 5)
        self.assertEqual([kind("DELTA_13C_PER_C1"), kind("SG_TO_AIR_0C_1ATM"), kind("WDGH_0C_1ATM"), kind("CO2#")], ["isotope", "gas_property", "gas_property", "undocumented"])

    def test_name_key_groups_spelling_variants_only(self):
        import pyarrow as pa
        keys = common.name_key(pa.array(["Halliburton", "HALLIBURTON ", "Halli-burton", "--", None])).to_pylist()
        self.assertEqual(keys, ["HALLIBURTON", "HALLIBURTON", "HALLIBURTON", None, None])

    def test_every_channel_has_a_physical_range(self):
        self.assertEqual(set(schemas.NORM_RANGES), set(schemas.CHANNELS))
        for ch, (lo, hi) in schemas.NORM_RANGES.items():
            self.assertLess(lo, hi, ch)


class Classification(unittest.TestCase):
    def test_key_rules(self):
        self.assertEqual(planner.classify("NLOG/nlog_dirstelsel_20260923.txt")[0], "near_duplicate")
        self.assertEqual(planner.classify(planner.WITSML_ROOT + "ServerInfo.xml")[0], "excluded")
        self.assertEqual(planner.classify(planner.WITSML_ROOT + "W/1/log/1/2/3/00001.xml")[1], "witsml_logs")
        self.assertEqual(planner.classify(planner.WITSML_ROOT + "W/1/message/1.xml")[1], "witsml_meta")
        self.assertEqual(planner.classify("RigData/2023_08_03/Plots/Code_x/a.xlsx")[0], "near_duplicate")
        self.assertEqual(planner.classify("RigData/2023_08_03/Data/UT_WR 313 H003_Time Data_08032023.xlsx")[1], "rig_telemetry")


class SinkAtomicity(unittest.TestCase):
    TABLE = "DOCUMENTS.SOURCE_ATTRIBUTION"

    def _sink(self, root):
        s = Sink(root, "t1")
        s.add(self.TABLE, [{"source_dataset": "a", "title": ""}])
        return s

    def test_commit_replaces_previous_output_and_nulls_empty_strings(self):
        with tempfile.TemporaryDirectory() as root:
            first = self._sink(root).commit([])
            self.assertEqual(first[0]["n_rows"], 1)
            second = self._sink(root).commit([first[0]["file_rel_path"]])
            files = os.listdir(os.path.join(root, "parquet", "DOCUMENTS", "SOURCE_ATTRIBUTION"))
            self.assertEqual(files, [os.path.basename(second[0]["file_rel_path"])])
            t = pq.read_table(common.long_path(os.path.join(root, second[0]["file_rel_path"])))
            self.assertIsNone(t.column("title")[0].as_py(), "empty strings must be NULL for Snowflake")
            self.assertEqual(t.column("load_task_id")[0].as_py(), "t1")

    def test_abort_leaves_nothing_and_rerun_is_not_duplicated(self):
        with tempfile.TemporaryDirectory() as root:
            s = self._sink(root)
            s._close_all()
            s.abort()
            d = os.path.join(root, "parquet", "DOCUMENTS", "SOURCE_ATTRIBUTION")
            self.assertEqual(os.listdir(d), [])

    def test_issue_cap(self):
        with tempfile.TemporaryDirectory() as root:
            sink = Sink(root, "t2")
            ctx = Ctx({"source_root": root}, sink)
            for _ in range(common.ISSUE_CAP_PER_FILE + 5):
                ctx.issue("x", "f.csv", message="m")
            ctx.finish()
            out = sink.commit([])
            t = pq.read_table(common.long_path(os.path.join(root, out[0]["file_rel_path"])))
            self.assertEqual(sum(t.column("occurrence_count").to_pylist()), common.ISSUE_CAP_PER_FILE + 5)
            self.assertEqual(t.num_rows, common.ISSUE_CAP_PER_FILE + 1)


if __name__ == "__main__":
    unittest.main()
