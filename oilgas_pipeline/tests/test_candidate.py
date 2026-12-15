from pathlib import Path
import subprocess
import os
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
from ai.release.package import checkout, sha
from ai.release.drift import compare


class CandidateTests(unittest.TestCase):
    @patch.dict(
        os.environ,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        XDG_CONFIG_HOME=os.devnull,
    )
    def test_git(self):
        with TemporaryDirectory() as tmp:

            def git(*args):
                return (
                    subprocess.check_output(
                        [
                            "git",
                            "-c",
                            "core.autocrlf=false",
                            "-c",
                            "commit.gpgsign=false",
                            "-c",
                            "user.name=Fixture",
                            "-c",
                            "user.email=local@example.invalid",
                            *args,
                        ],
                        cwd=tmp,
                    )
                    .decode()
                    .strip()
                )

            git("init", "--quiet", "-b", "main")
            root = Path(tmp) / "oilgas_pipeline"
            root.mkdir()
            fixture = root / "safe.sql"
            fixture.write_bytes(b"select 1\n")
            git("add", "oilgas_pipeline/safe.sql")
            git("commit", "-qm", "fixture")
            head = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", head)
            with (
                patch("ai.release.package.ROOT", root),
                patch(
                    "ai.release.package.sources",
                    return_value={"safe.sql": sha(fixture)},
                ),
            ):
                checkout(head)
                with self.assertRaises(ValueError):
                    checkout("main")
                fixture.write_bytes(b"select 2\n")
                with self.assertRaises(ValueError):
                    checkout(head)

    def test_drift(self):
        fields = "definitions grants versions source corpus stage search model policies agents dependencies".split()
        baseline = dict.fromkeys(fields, "hash")
        self.assertFalse(compare(baseline, baseline))
        for k in fields:
            changed = dict(baseline)
            changed[k] = "other"
            self.assertEqual(compare(baseline, changed), [k])
        self.assertTrue(compare({}, {}))
