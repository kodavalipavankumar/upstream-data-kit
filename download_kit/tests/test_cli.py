"""Offline subprocess checks of the existing-ZIP workflow and CLI planning.

Fixtures are artificial software-test inputs, never represented as field data.
The subprocesses explicitly block sockets to catch unintended network requests.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


KIT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.kit = self.root / "kit"
        self.kit.mkdir()
        for name in ("download_data.py", "download_core.py", "catalog.json"):
            shutil.copy2(KIT / name, self.kit / name)
        self.output = self.root / "data"
        self.network_marker = self.root / "network-attempted"
        blocker = self.root / "network_blocker"
        blocker.mkdir()
        (blocker / "sitecustomize.py").write_text(
            "import os, socket\n"
            "from pathlib import Path\n"
            "def blocked(*args, **kwargs):\n"
            "    Path(os.environ['TEST_NETWORK_MARKER']).write_text('unexpected network request')\n"
            "    raise RuntimeError('External network disabled in offline CLI test')\n"
            "socket.create_connection = blocked\n"
            "socket.socket.connect = blocked\n",
            encoding="utf-8",
        )
        self.env = {**os.environ, "PYTHONPATH": str(blocker),
                    "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                    "TEST_NETWORK_MARKER": str(self.network_marker)}

    def tearDown(self):
        try:
            self.assertFalse(self.network_marker.exists(), "An offline command tried to connect to a network")
        finally:
            self.temp.cleanup()

    def cli(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, str(self.kit / "download_data.py"), *map(str, args)],
            cwd=self.root, env=self.env, capture_output=True, text=True,
            encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, code, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        return result

    def fixture_zip(self):
        downloads = self.root / "existing downloads"
        downloads.mkdir(exist_ok=True)
        path = downloads / "FracFocus réel.zip"
        csv_bytes = ("\ufeffWellName,井戸名,API\n" + "TEST,fixture,0000000000\n" * 20_000).encode("utf-8")
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as out:
            out.writestr("français/測定.csv", csv_bytes)
            out.writestr("README.txt", "Artificial offline test fixture only.")
        return path

    def test_list_and_plan_are_offline_and_do_not_create_output(self):
        listed = self.cli("list")
        self.assertIn("fracfocus", listed.stdout)
        self.assertIn("volve", listed.stdout)
        planned = self.cli("plan", "--profile", "starter", "--dataset", "volve", "--out", self.output)
        self.assertIn("Known download bytes", planned.stdout)
        self.assertFalse(self.output.exists())

    def test_manual_only_download_returns_two_and_reports_incomplete_work(self):
        self.cli("download", "--dataset", "volve", "--out", self.output, code=2)
        reports = list((self.output / "metadata").glob("download_run_*.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["manual_acquisition_required"], 1)
        self.assertEqual(report["results"][0]["status"], "manual_acquisition_required")
        self.assertFalse((self.output / "raw").exists())

    def test_register_existing_fracfocus_archive_without_copying(self):
        archive = self.fixture_zip()
        original_bytes = archive.read_bytes()
        original_time = archive.stat().st_mtime_ns
        self.cli("register", "--dataset", "fracfocus", "--file", archive, "--out", self.output)
        self.assertEqual(archive.read_bytes(), original_bytes)
        self.assertEqual(archive.stat().st_mtime_ns, original_time)
        self.assertFalse((self.output / "raw").exists())
        records = list((self.output / "metadata" / "registered").glob("*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(Path(record["local_path"]), archive.resolve())
        self.assertEqual(record["sha256"], hashlib.sha256(original_bytes).hexdigest())
        self.assertFalse(record["publisher_hash_verified"])

    def test_register_extract_inventory_handles_unicode_and_bounded_headers(self):
        archive = self.fixture_zip()
        self.cli("register", "--dataset", "fracfocus", "--file", archive, "--out", self.output, "--extract")
        self.cli("extract", "--dataset", "fracfocus", "--out", self.output)
        self.cli("inventory", "--out", self.output, "--csv-headers")
        inventory = json.loads((self.output / "metadata" / "inventory.json").read_text(encoding="utf-8"))
        records = inventory["files"]
        self.assertFalse(any(Path(r["path"]).name == ".extraction_receipt.json" for r in records))
        previews = [r for r in records if "header_preview" in r]
        self.assertEqual(len(previews), 1)
        preview = previews[0]
        self.assertEqual(preview["header_preview"], ["WellName", "井戸名", "API"])
        self.assertEqual(preview["preview_bytes_limit"], 65_536)
        self.assertIsNone(preview["row_count"])
        self.assertGreater(preview["size_bytes"], preview["preview_bytes_limit"])
        self.assertEqual(sum(r["layer"] == "registered_external" for r in records), 1)

    def test_extract_rejects_archive_changed_since_registration(self):
        archive = self.fixture_zip()
        self.cli("register", "--dataset", "fracfocus", "--file", archive, "--out", self.output)
        with zipfile.ZipFile(archive, "a") as out:
            out.writestr("changed.txt", "This file was added after registration.")
        self.cli("extract", "--dataset", "fracfocus", "--out", self.output, code=1)
        self.assertFalse((self.output / "extracted").exists())

    def test_utf8_character_at_preview_boundary_does_not_corrupt_header(self):
        raw = self.output / "raw" / "fracfocus"
        raw.mkdir(parents=True)
        header = "\ufeffWellName,井戸名,API\n".encode("utf-8")
        # A two-byte character starts at byte 65,535, so a 65,536-byte
        # prefix ends halfway through it. The complete file is valid UTF-8.
        body = header + b"x" * (65_535 - len(header)) + "é\n".encode("utf-8")
        (raw / "boundary.csv").write_bytes(body)
        self.cli("inventory", "--out", self.output, "--csv-headers")
        inventory = json.loads((self.output / "metadata" / "inventory.json").read_text(encoding="utf-8"))
        preview = inventory["files"][0]
        self.assertEqual(preview["header_preview"], ["WellName", "井戸名", "API"])
        self.assertEqual(preview["encoding_guess"], "utf-8-sig")


if __name__ == "__main__":
    unittest.main()
