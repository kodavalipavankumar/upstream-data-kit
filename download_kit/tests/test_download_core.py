"""Offline integration tests for download integrity and safe archive handling.

All HTTP responses and archive contents in this file are tiny artificial TEST
fixtures. They are not oilfield data and are never bundled as demo observations.
Run from the kit directory with: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
import zipfile

from download_core import download_file, extract_archive


TEST_BYTES = (b"OFFLINE_TEST_FIXTURE_0123456789\n" * 150_000)


class FixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        state = self.server.fixture_state
        state["requests"].append({name.lower(): value for name, value in self.headers.items()})
        request_number = len(state["requests"])
        if state.get("first_status") and request_number == 1:
            self.send_response(state["first_status"])
            self.send_header("Content-Length", "0")
            self.send_header("Retry-After", "0")
            self.end_headers()
            return

        data = state["body"]
        etag = state.get("etag", '"fixture-v1"')
        range_value = self.headers.get("Range")
        should_resume = bool(range_value) and not state.get("ignore_range")
        if not state.get("ignore_if_range") and self.headers.get("If-Range") not in (None, etag):
            should_resume = False
        start = int(range_value.removeprefix("bytes=").split("-", 1)[0]) if should_resume else 0
        body = data[start:]
        self.send_response(206 if should_resume else 200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", state.get("content_type", "application/octet-stream"))
        self.send_header("ETag", etag)
        self.send_header("Accept-Ranges", "bytes")
        if should_resume:
            advertised_start = start + (1 if state.get("bad_range") else 0)
            self.send_header("Content-Range", f"bytes {advertised_start}-{len(data) - 1}/{len(data)}")
        self.end_headers()
        if state.get("drop_first") and request_number == 1:
            # More than two usual download chunks, so the interrupted transfer
            # has useful saved bytes even with a 1 MiB read buffer.
            self.wfile.write(body[: 2 * 1024 * 1024 + 123])
            self.wfile.flush()
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Expected when the client rejects MIME type or Content-Range
            # before reading the rest of a deliberately invalid response.
            pass


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = {"body": TEST_BYTES, "requests": []}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.server.fixture_state = self.state
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()
        self.proxy_env = patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        self.proxy_env.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/fixture.bin"
        self.destination = self.root / "fixture.bin"

    def tearDown(self):
        self.proxy_env.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def interrupted(self):
        self.state["drop_first"] = True
        with self.assertRaises(Exception):
            download_file(self.url, self.destination, retries=0)
        self.assertFalse(self.destination.exists())
        partial = self.destination.with_name(self.destination.name + ".part")
        self.assertTrue(partial.exists(), "An interrupted transfer should remain resumable")
        self.assertGreater(partial.stat().st_size, 0)
        self.assertLess(partial.stat().st_size, len(TEST_BYTES))

    def test_download_verifies_content_and_skips_completed_receipt(self):
        digest = hashlib.sha256(TEST_BYTES).hexdigest()
        result = download_file(self.url, self.destination, expected_sha256=digest, expected_size=len(TEST_BYTES))
        self.assertEqual(self.destination.read_bytes(), TEST_BYTES)
        self.assertEqual(result["sha256"], digest)
        receipt = json.loads(self.destination.with_name("fixture.bin.receipt.json").read_text())
        self.assertEqual(receipt["sha256"], digest)
        first_request_count = len(self.state["requests"])
        again = download_file(self.url, self.destination, expected_sha256=digest, expected_size=len(TEST_BYTES))
        self.assertEqual(again["status"], "existing")
        self.assertEqual(len(self.state["requests"]), first_request_count)

    def test_interrupted_download_resumes_without_duplicate_bytes(self):
        self.interrupted()
        download_file(self.url, self.destination, expected_sha256=hashlib.sha256(TEST_BYTES).hexdigest(), retries=0)
        self.assertEqual(self.destination.read_bytes(), TEST_BYTES)
        followup = self.state["requests"][-1]
        self.assertIn("range", followup)
        self.assertEqual(followup.get("if-range"), '"fixture-v1"')

    def test_server_ignoring_range_restarts_instead_of_appending(self):
        self.interrupted()
        self.state["ignore_range"] = True
        download_file(self.url, self.destination, expected_sha256=hashlib.sha256(TEST_BYTES).hexdigest(), retries=0)
        self.assertEqual(self.destination.read_bytes(), TEST_BYTES)

    def test_changed_source_validator_restarts_from_new_body(self):
        self.interrupted()
        new_body = TEST_BYTES[::-1]
        self.state.update(body=new_body, etag='"fixture-v2"')
        download_file(self.url, self.destination, retries=1)
        self.assertEqual(self.destination.read_bytes(), new_body)

    def test_changed_etag_on_partial_response_does_not_mix_versions(self):
        self.interrupted()
        new_body = TEST_BYTES[::-1]
        # A misbehaving server returns 206 despite a stale If-Range. The
        # downloader must notice the changed ETag before appending those bytes.
        self.state.update(body=new_body, etag='"fixture-v2"', ignore_if_range=True)
        download_file(self.url, self.destination, retries=2)
        self.assertEqual(self.destination.read_bytes(), new_body)
        self.assertNotIn("range", self.state["requests"][-1])

    def test_inconsistent_content_range_never_becomes_completed_file(self):
        self.interrupted()
        self.state["bad_range"] = True
        with self.assertRaises(Exception):
            download_file(self.url, self.destination, retries=0)
        self.assertFalse(self.destination.exists())

    def test_html_login_page_is_not_saved_as_dataset(self):
        self.state.update(body=b"<!doctype html><html><body>Sign in to continue</body></html>", content_type="text/html")
        with self.assertRaises(Exception):
            download_file(self.url, self.destination, retries=0)
        self.assertFalse(self.destination.exists())

    def test_digest_mismatch_never_becomes_completed_file(self):
        with self.assertRaises(Exception):
            download_file(self.url, self.destination, expected_sha256="0" * 64, retries=0)
        self.assertFalse(self.destination.exists())

    def test_retryable_service_error_can_recover(self):
        self.state["first_status"] = 503
        download_file(self.url, self.destination, retries=1)
        self.assertEqual(self.destination.read_bytes(), TEST_BYTES)
        self.assertEqual(len(self.state["requests"]), 2)

    def test_unknown_existing_file_is_preserved(self):
        self.destination.write_bytes(b"pre-existing user data")
        with self.assertRaises(Exception):
            download_file(self.url, self.destination, retries=0)
        self.assertEqual(self.destination.read_bytes(), b"pre-existing user data")

    def test_download_byte_limit_prevents_completion(self):
        with self.assertRaises(Exception):
            download_file(self.url, self.destination, max_bytes=128, retries=0)
        self.assertFalse(self.destination.exists())


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "extracted"

    def tearDown(self):
        self.temp.cleanup()

    def make_zip(self, name="fixture.zip", members=None):
        archive = self.root / name
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as out:
            for member, data in (members or {"nested/fixture.txt": b"offline fixture"}).items():
                out.writestr(member, data)
        return archive

    def test_zip_extract_is_repeatable_and_preserves_archive(self):
        archive = self.make_zip()
        original = archive.read_bytes()
        extract_archive(archive, self.target)
        self.assertEqual((self.target / "nested" / "fixture.txt").read_bytes(), b"offline fixture")
        extract_archive(archive, self.target)
        self.assertEqual(archive.read_bytes(), original)
        self.assertTrue((self.target / ".extraction_receipt.json").is_file())

    def test_tar_regular_file_can_be_extracted(self):
        archive = self.root / "fixture.tar"
        with tarfile.open(archive, "w") as out:
            contents = b"offline tar fixture"
            item = tarfile.TarInfo("nested/fixture.txt")
            item.size = len(contents)
            out.addfile(item, io.BytesIO(contents))
        extract_archive(archive, self.target)
        self.assertEqual((self.target / "nested" / "fixture.txt").read_bytes(), b"offline tar fixture")

    def test_zip_rejects_traversal_absolute_and_windows_paths(self):
        unsafe_names = ["../escape.csv", "..\\escape.csv", "C:/escape.csv", "C:\\escape.csv", "folder/name:stream", str(self.root / "escape.csv")]
        for index, unsafe in enumerate(unsafe_names):
            with self.subTest(member=unsafe):
                archive = self.make_zip(f"bad{index}.zip", {unsafe: b"must not escape"})
                with self.assertRaises(Exception):
                    extract_archive(archive, self.target)
                self.assertFalse((self.root / "escape.csv").exists())
                self.assertFalse(self.target.exists())

    def test_zip_rejects_symlink_entries(self):
        archive = self.root / "symlink.zip"
        with zipfile.ZipFile(archive, "w") as out:
            info = zipfile.ZipInfo("linked")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            out.writestr(info, "../outside")
        with self.assertRaises(Exception):
            extract_archive(archive, self.target)
        self.assertFalse(self.target.exists())

    def test_tar_rejects_links_and_special_files(self):
        for index, member_type in enumerate((tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE)):
            with self.subTest(member_type=member_type):
                archive = self.root / f"bad{index}.tar"
                with tarfile.open(archive, "w") as out:
                    info = tarfile.TarInfo("linked")
                    info.type = member_type
                    info.linkname = "../outside"
                    out.addfile(info)
                with self.assertRaises(Exception):
                    extract_archive(archive, self.target)
                self.assertFalse(self.target.exists())

    def test_extraction_limit_and_existing_target_are_respected(self):
        archive = self.make_zip(members={"fixture.txt": b"x" * 1024})
        with self.assertRaises(Exception):
            extract_archive(archive, self.target, max_bytes=512)
        self.assertFalse(self.target.exists())
        self.target.mkdir()
        marker = self.target / "user_data.txt"
        marker.write_text("keep this")
        with self.assertRaises(Exception):
            extract_archive(archive, self.target)
        self.assertEqual(marker.read_text(), "keep this")


if __name__ == "__main__":
    unittest.main()
