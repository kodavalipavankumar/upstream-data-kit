from pathlib import Path
import tempfile
import unittest
from ai.ci.semantic import Target
from ai.release.package import package, bootstrap, write_bundle, verify, pin
from ai.release.delivery import named, Candidate
from ai.ci.check import check


class Bundle(unittest.TestCase):
    def test_static(self):
        check()

    def test_mechanisms(self):
        t = Target("DEV", "R0002")
        packages = [
            package(t, "a" * 64, "2026-12-14", mode=mode)
            for mode in ("manual", "sql", "dbt")
        ]
        self.assertEqual(packages[0][0], packages[1][0])
        self.assertNotIn("semantic/SV01.sql", packages[2][0])
        self.assertTrue(all(m["graph"] == packages[0][1]["graph"] for _, m in packages))
        self.assertEqual(len(bootstrap(t, "https://github.com/owner/private.git")), 3)
        for mode in ("manual", "sql"):
            with self.assertRaises(ValueError):
                package(Target("PROD", "R0001"), "a" * 64, "2026-12-14", mode=mode)

    def test_readback(self):
        t = Target("DEV", "R0002")
        f, m = package(t, "a" * 64, "2026-12-14", thin=False, corpus="b" * 64)
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "attempt"
            write_bundle(folder, f, m)
            with self.assertRaises(PermissionError):
                Candidate(None, m, folder, "a" * 64)
            (folder / "rendered" / "deploy" / "volve_agent.sql").write_text("modified")
            with self.assertRaises(ValueError):
                verify(folder / "rendered", m["rendered"])

    def test_pin(self):
        t = Target("DEV", "R0002")
        seen = named([{"version": "VERSION$1"}, {"version": "LIVE"}])
        for added in [set(), {"VERSION$1"}, {"VERSION$2", "VERSION$3"}]:
            with self.assertRaises(ValueError):
                pin(t, "VOLVE_AGENT", seen, seen | added)
        sql, smoke = pin(t, "VOLVE_AGENT", seen, seen | {"VERSION$7"})
        self.assertIn("VERSION$7", sql)
        self.assertIn("!VERSION$7", smoke)
