"""Installed A/B rotation on loopback. The OS process and service HTTP are test doubles."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timedelta, timezone
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.exceptions import InvalidSignature

from ai.control_plane.inventory import _sign
from ai.control_plane.trust import atomic, builds, read
from ai.release.snapshot import digest
from ops import serving_worker as service


class Versions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.location = self.root / "live"
        self.map = self.root / "trust"
        self.keys = {}
        self.pins = {}
        self.attestations = {}
        self.end = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        for version in ("a", "b"):
            commit = version * 40
            install = self.root / commit / "oilgas_pipeline"
            source = install / "ops" / "portal.py"
            source.parent.mkdir(parents=True)
            (install / "requirements.lock").write_text("pinned")
            source.write_text("from ops import engine\n")
            (install / "ops" / "engine.py").write_text(f"BUILD='{version}'")
            (install / "ops" / "history.py").write_text("NEVER_IMPORTED=True")
            exe = (
                install
                / ".venv"
                / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            )
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"unit-test placeholder")
            self.keys[commit] = [Ed25519PrivateKey.generate() for _ in range(2)]
            owner, validator = self.keys[commit]
            seal = digest(commit)
            policy = dict(seal=seal)
            path = self.root / (commit + ".policy")
            atomic(path, _sign(owner, "broker-policy", "account", self.end, policy))
            self.pins[seal] = dict(
                policy=str(path),
                owner=owner.public_key().public_bytes_raw().hex(),
                validator=validator.public_key().public_bytes_raw().hex(),
            )
            cfg = builds(install)
            state = dict(
                commit=commit,
                seal=seal,
                serving=cfg["serving"],
                binding=digest(policy),
                lane="active",
                operation="",
            )
            self.attestations[commit] = _sign(
                validator, "live-state", "account", self.end, state
            )
            self.assertNotEqual(cfg["control"], cfg["serving"])
        atomic(self.map, self.pins)
        for fixed in (
            patch.dict(
                os.environ,
                {"OILGAS_LOCATOR": "account", "OILGAS_RELEASE_ROOTS": str(self.map)},
                clear=True,
            ),
            patch.object(
                service,
                "private_path",
                lambda name, **kw: {
                    "FRESHNESS": self.location,
                    "RELEASE_ROOTS": self.map,
                }.get(name, self.root),
            ),
        ):
            fixed.start()
            self.addCleanup(fixed.stop)

    def select(self, commit):
        nxt = self.location.with_suffix(".next")
        atomic(nxt, self.attestations[commit])
        os.replace(nxt, self.location)
        return service.selection("active")

    def test_cold_launch_and_real_build_selection_for_rollback(self):
        launched = []

        def spawn(args, *, env, cwd, stdin):
            commit = cwd.parent.name
            self.assertEqual(env["OILGAS_SERVING_SEAL"], digest(commit))
            self.assertEqual(
                env["OILGAS_OWNER_PUBLIC"], self.pins[digest(commit)]["owner"]
            )
            self.assertTrue(Path(args[0]).is_relative_to(cwd / ".venv"))
            self.assertEqual(
                args[-6:], ["--lane", "active", "--port", "8080", "--operation", ""]
            )
            launched.append(commit)
            return Mock(poll=lambda: None)

        def verified(seal, *, installed):
            cfg = builds(installed)
            return dict(
                expected=dict(runtime=dict(cfg, build_commit=installed.parent.name))
            ), {}

        with (
            patch.object(service, "AttestedReader") as reader,
            patch.object(service.subprocess, "Popen", side_effect=spawn),
            patch.object(service.requests, "Session") as session,
        ):
            reader.return_value.load.side_effect = verified
            session.return_value.__enter__.return_value.get.return_value = Mock(
                status_code=200, json=lambda: {"status": "ready"}
            )
            for commit in ("a" * 40, "b" * 40, "a" * 40):
                selected = self.select(commit)
                process = service.start(selected, "active", 8080)
                service.stop(process)
                process.terminate.assert_called_once()
            self.assertEqual(launched, ["a" * 40, "b" * 40, "a" * 40])
            cfg = self.root / commit / "oilgas_pipeline"
            old = builds(cfg)
            (cfg / "ops" / "history.py").write_text("EDITED=True")
            self.assertEqual(old, builds(cfg))
            (cfg / "ops" / "engine.py").write_text("CHANGED=1")
            self.assertNotEqual(old, builds(cfg))
            with self.assertRaises(PermissionError):
                service.start(selected, "active", 8080)
            self.assertEqual(len(launched), 3)

    def test_wrong_lane_and_rotation_fail_closed(self):
        self.select("b" * 40)
        with self.assertRaises(PermissionError):
            service.selection("canary")
        swapped = read(self.map)
        b = swapped[digest("b" * 40)]
        b["validator"] = swapped[digest("a" * 40)]["validator"]
        atomic(self.root / "rotated", swapped)
        os.replace(self.root / "rotated", self.map)
        with self.assertRaises(InvalidSignature):
            service.selection("active")
