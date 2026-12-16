"""Synthetic blind custody protocol. No external account, real cases, scoring or acceptance."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from ai.release.snapshot import digest
from ops import blind


def synthetic():
    rows = []
    for risk, tool in (
        ("routing", "analyst"),
        ("numerical", "analyst"),
        ("documents", "search"),
        ("bridge", "bridge"),
        ("access", "deny"),
        ("session", "session"),
        ("connector", "connector"),
    ):
        denied = risk == "access"
        case = dict(
            id=risk,
            question="Synthetic only " + risk,
            role="restricted" if denied else "consumer",
            routes=["example"],
            require=[tool],
            forbid=[],
            ref="unit" if risk == "numerical" else None,
            prior="routing" if risk == "session" else None,
            status="DENIED" if denied else "OK",
        )
        actor = dict(
            subject="restricted" if denied else "authorized",
            tenant="demo",
            persona="structured" if denied else "full",
            resource="investigation",
        )
        rows.append(
            dict(
                case=case,
                actor=actor,
                risk=risk,
                labels=["example"] if risk == "documents" else [],
                truth=["t", [["1"]]] if risk == "numerical" else None,
            )
        )
    return rows


class Custodian(TestCase):
    def test_commitment_prevents_relabelling_actor_swaps_and_known_cases(self):
        data = synthetic()

        def freeze(samples):
            return blind.commitment(
                samples,
                dict(corpus=digest("corpus")),
                digest("public"),
                digest("nonce"),
                {digest("known")},
            )

        frozen = freeze(data)
        for field, value in (("labels", ["different"]), ("truth", ["t", [["2"]]])):
            new = deepcopy(data)
            new[1][field] = value
            self.assertNotEqual(frozen["gold_root"], freeze(new)["gold_root"])
        swapped = deepcopy(data)
        swapped[2]["actor"]["subject"] = "another"
        self.assertNotEqual(frozen["gold_root"], freeze(swapped)["gold_root"])
        for bad in (
            dict(question="known"),
            dict(question=data[1]["case"]["question"]),
            dict(require=[]),
        ):
            new = deepcopy(data)
            new[0]["case"].update(bad)
            with self.assertRaises(PermissionError):
                freeze(new)
        with self.assertRaises(PermissionError):
            freeze(data[:-1])

    def test_private_full_event_cipher_is_bound_to_the_actual_tickets(self):
        key = X25519PrivateKey.generate()
        payload = dict(event=dict(synthetic="private observations", rows=[123]))
        tickets = dict(scope="bound")
        encrypted = blind.encrypt(payload, tickets, key.public_key().public_bytes_raw())
        self.assertNotIn("private", encrypted)
        self.assertEqual(blind.decrypt(encrypted, tickets, key), payload)
        for ticket, secret in (
            (dict(scope="new"), key),
            (tickets, X25519PrivateKey.generate()),
        ):
            with self.assertRaises(InvalidTag):
                blind.decrypt(encrypted, ticket, secret)

    def test_live_submission_uses_validator_lane_and_cannot_silently_replay(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            key = root / "key"
            key.write_text("unit-test-token")
            event = synthetic()[0]
            rules = dict(
                subjects={
                    "authorized": dict(
                        lanes=["validation"], tenant="demo", persona="full"
                    )
                },
                revoked=[],
            )
            job, actor = blind._job(event, rules)
            scope = dict(
                seal=digest("sample"),
                release="R0099",
                suite="blind",
                lane="validation",
                operation=digest("freeze"),
            )
            reply = dict(
                status="OK",
                path="DIRECT",
                evidence={},
                synthesis={},
                request=uuid4().hex,
                release="R0099",
                conversation=uuid4().hex,
                revision=1,
                correlation=uuid4().hex,
            )
            with (
                patch.object(blind.runner, "private", return_value=key),
                patch.object(blind.runner, "post", return_value=(200, reply)) as remote,
            ):
                args = (root, job, event["case"], None, 8081, scope, actor)
                response = blind.runner.stage(*args)
                self.assertEqual(blind.runner.stage(*args), response)
                remote.assert_called_once()
                self.assertEqual(remote.call_args.args[0], 8081)
                self.assertNotIn("Synthetic only", str(response))

    def test_independent_result_and_precommitted_truth_have_to_match(self):
        case = synthetic()[1]
        seal = digest("seal")
        rules = dict(
            subjects={
                "authorized": dict(lanes=["validation"], tenant="demo", persona="full")
            },
            revoked=[],
        )
        context = (
            dict(graph=dict(config=dict(as_of="2026-01-01"))),
            {},
            dict(runtime=dict(harness="x", model="test"), source="s", corpus="k"),
            "test",
            rules,
        )
        scope = dict(lane="validation", seal=seal, release="R0099")
        cid = uuid4().hex
        event = dict(
            trace=dict(input="hash", completed=blind.now()),
            result=dict(evidence={}, request=uuid4().hex),
        )
        proof = dict(event=digest(event), ids={}, checks={}, query=uuid4().hex)
        saved = dict(correlation=cid, code=200)
        tickets = dict(
            tickets=[dict(correlation=cid, actor=case["actor"], input="hash")]
        )
        material = dict(
            results={cid: dict(event=event, proof=proof)},
            truth=dict(unit=["t", [["9"]]]),
            queries={},
        )
        with (
            patch.object(blind.runner, "_manifest", return_value={}),
            patch.object(blind.runner, "_capture", return_value=(saved, event)),
            patch.object(blind, "expected_ids", return_value={}),
        ):
            with self.assertRaisesRegex(PermissionError, "oracle mismatch"):
                blind.evaluate([case], None, scope, tickets, material, context, {})
