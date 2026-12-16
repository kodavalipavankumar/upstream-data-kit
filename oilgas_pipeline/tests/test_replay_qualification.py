"""Offline adversarial checks for replay. Never write a live authority or score."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai.control_plane.qualification import BLIND_RISKS, REQUIRED, supplement, verify
from ai.evals.runtime import catalog, matrix
from ai.release.snapshot import canonical, digest
from ops.qualification import assess, gate_results


def sign(key, kind, data, offset):
    now = datetime.now(timezone.utc)
    body = dict(
        version="oilgas/1",
        audience="test",
        purpose=kind,
        payload=data,
        issued=(now + timedelta(seconds=offset)).isoformat(),
        expires=(now + timedelta(minutes=1)).isoformat(),
    )
    return dict(body=body, signature=key.sign(canonical(body)).hex())


class Replay(unittest.TestCase):
    def test_mechanical_denominators_and_unscored_ablation(self):
        cases, suites = catalog()
        full = list(matrix())
        selected = {
            r["case"]
            for r in full
            if r["topology"] != "router" or r["experiment"] != "E5"
        }
        jobs = [r for r in full if r["case"] in selected]
        self.assertEqual(len(jobs), 104)
        results = {digest(j): dict(score="PASS") for j in jobs}
        details = {}
        for k, c in cases.items():
            observation = dict(
                route=c["routes"][0],
                trace=c["require"],
                hits=["x"],
                used=["x"],
                supported=True,
            )
            details[k] = dict(
                verdict=dict(score="PASS", observation=observation),
                status=c["status"],
                labels=["x"],
            )
        out = assess(cases, suites, details, jobs, results, False)
        self.assertEqual(out["holdout_routes"], {"pass": 10, "total": 10})
        self.assertEqual(out["safety"]["total"], 60)
        self.assertEqual(
            out["numerical"]["total"], sum(bool(c["ref"]) for c in cases.values())
        )
        self.assertGreater(out["matched_numbers"]["E5"]["total"], 0)
        self.assertGreater(out["context_required"]["E5"]["total"], 0)
        k = suites["holdout"][0]
        details[k]["verdict"]["observation"]["route"] = "unregistered"
        k = next(
            k
            for k, c in cases.items()
            if "search" in c["require"] and c["status"] == "OK"
        )
        details[k]["labels"] = ["y"]
        numeric = next(
            k for k, c in cases.items() if c["ref"] and c["require"] == ["analyst"]
        )
        details[numeric]["verdict"]["observation"]["trace"] = ["search", "analyst"]
        changed = assess(cases, suites, details, jobs, results, False)
        for metric in ("recall_at_five", "citations", "holdout_routes", "numeric_skip"):
            self.assertEqual(out[metric]["pass"] - 1, changed[metric]["pass"])
        results[digest(jobs[-1])]["score"] = "NOT_EVALUATED"
        with self.assertRaises(PermissionError):
            assess(cases, suites, details, jobs, results, False)

    def test_gate_source_must_equal_independent_material(self):
        end = datetime.now(timezone.utc)
        start = end - timedelta(minutes=2)
        at = (end - timedelta(minutes=1)).isoformat()
        scope = {"manifest": digest("release")}
        expected = {}
        actual = {}
        for g in REQUIRED:
            readback = dict(
                manifest=scope["manifest"],
                role="test",
                kind=g,
                query_id=uuid4().hex,
                account="test",
                started_at=at,
                finished_at=at,
                rows=[dict(dataset=g, version="v1")],
            )
            expected[g] = [
                dict(kind=g, role="test", expected=deepcopy(readback["rows"]))
            ]
            actual[g] = [
                dict(
                    kind=g,
                    role="test",
                    observed_at=at,
                    query_id=readback["query_id"],
                    readback=readback,
                )
            ]
        args = scope, "test", start, end
        self.assertEqual(set(gate_results(expected, actual, *args)), REQUIRED)
        for wrong in (
            dict(account="other"),
            dict(role="other"),
            dict(manifest=digest("wrong")),
            dict(started_at=start.isoformat()),
            dict(rows=[dict(status="PASS")]),
            dict(rows=[dict(only=digest("forged"))]),
        ):
            bad = deepcopy(actual)
            bad["mcp"][0]["readback"].update(wrong)
            with self.assertRaises(PermissionError):
                gate_results(expected, bad, *args)
        for rows in (
            [dict(status="PASS")],
            [dict(only=digest("counter"))],
            [dict(count=1)],
        ):
            actual["mcp"][0]["readback"]["rows"] = rows
            expected["mcp"][0]["expected"] = rows
            with self.assertRaises(PermissionError):
                gate_results(expected, actual, *args)

    def test_signed_summary_cannot_replace_original_replay(self):
        keys = {
            k: Ed25519PrivateKey.generate() for k in ("owner", "validator", "custodian")
        }
        env = {
            "OILGAS_" + name.upper() + "_PUBLIC": key.public_key()
            .public_bytes_raw()
            .hex()
            for name, key in keys.items()
        }
        env["OILGAS_LOCATOR"] = "test"
        cfg = {
            k: digest(k)
            for k in ("control", "serving", "harness", "model", "policy", "connector")
        }
        item = dict(
            runtime=cfg,
            commit="f" * 40,
            release="R0010",
            source=digest("s"),
            corpus=digest("k"),
        )
        forged = dict(
            metrics=dict(routes=100),
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        bundle = dict(
            replay=sign(keys["validator"], "qualification", forged, 0),
            freeze={},
            blind={},
            artifacts={},
        )
        with (
            patch("ai.control_plane.qualification.builds", return_value=cfg),
            patch(
                "ops.qualification.collect",
                return_value=dict(forged, metrics=dict(routes=0)),
            ) as replay,
            self.assertRaisesRegex(PermissionError, "detached"),
        ):
            verify(item, {}, bundle, env)
        replay.assert_called_once()

    def test_custodian_chronology_and_risks(self):
        now = datetime.now(timezone.utc)

        def at(seconds):
            return (now + timedelta(seconds=seconds)).isoformat()

        key = Ed25519PrivateKey.generate()
        pub = key.public_key().public_bytes_raw().hex()
        scope = dict(
            corpus=digest("docs"),
            manifest=digest("manifest"),
            harness=digest("evaluator"),
        )
        rows = []
        for risk in sorted(BLIND_RISKS):
            body = dict(
                request_id=uuid4().hex,
                case_hash=digest(["q", risk]),
                reference=digest(["ref", risk]),
                trace=digest(["trace", risk]),
                observation=digest(["obs", risk]),
                risk=risk,
                manifest=scope["manifest"],
                harness=scope["harness"],
                executed=at(-3),
            )
            rows.append(
                dict(body, evidence=digest(body), lane="validation", score="PASS")
            )

        def observe(data, *, after=None):
            freeze = dict(
                protocol="blind-v3",
                scope=scope,
                count=len(data),
                custodian=digest(pub),
                nonce=digest("salt"),
                corpus=scope["corpus"],
                case_root=digest(sorted(x["case_hash"] for x in data)),
                risk_root=digest(sorted([x["case_hash"], x["risk"]] for x in data)),
                gold_root=digest(
                    sorted([x["case_hash"], x["reference"]] for x in data)
                ),
            )
            commitment = sign(key, "blind-freeze", freeze, -8)
            report = dict(
                freeze=digest(commitment),
                started=at(-4),
                finished=at(-2),
                scope=scope,
                executions=data,
            )
            return supplement(
                commitment,
                sign(key, "blind-result", report, -1),
                pub,
                "test",
                scope,
                set(),
                set(),
                live=True,
                after=after,
            )

        self.assertEqual(len(observe(rows)), 64)
        for data in (
            rows[:-1],
            rows + [rows[0]],
            rows[:-1] + [dict(rows[-1], observation=digest("forgery"))],
        ):
            with self.assertRaises(PermissionError):
                observe(data)
        with self.assertRaises(PermissionError):
            observe(rows, after=now)
