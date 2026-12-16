"""Synthetic signature and custody regressions. No external service or trusted keys."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai.control_plane import inventory as inv
from ai.control_plane.trust import AttestedReader
from ai.release.snapshot import digest
from ops.custody import permissions, CONSUMER, VALIDATOR, DOCS, STRUCTURED


class SignedInventory(TestCase):
    def setUp(self):
        self.keys = {
            actor: Ed25519PrivateKey.generate()
            for actor in ("owner", "validator", "custodian")
        }
        self.roots = {
            actor: key.public_key().public_bytes_raw().hex()
            for actor, key in self.keys.items()
        }
        self.end = "2098-12-30T00:00:00+00:00"
        self.account = "TEST"
        self.address = "https://mcp.example.org/mcp"
        self.config = dict(
            paths=["MULTI", "DIRECT"],
            model="fixture",
            expires=self.end,
            revoked=[],
            callers=[
                dict(
                    lane=lane,
                    principal=name,
                    tenant="fixture",
                    scopes=sorted(inv.SCOPES),
                    expires=self.end,
                )
                for lane, name in (
                    ("active", "OILGAS_PROD_CONSUMER_SVC"),
                    ("validation", "OILGAS_VALIDATOR_SVC"),
                )
            ],
            external=dict(
                resource=digest(self.address),
                issuer=digest("https://mcp.example.org"),
                provider_policy="a" * 64,
                deployment="b" * 64,
                tools=digest([inv.schema(k, v[0]) for k, v in inv.TOOLS.items()]),
                credential_binding="c" * 64,
            ),
        )
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.candidate = dict(
            config={"test": True}, inputs={"fixture": "x"}, commit="b" * 40
        )
        self.graph = dict(
            inputs=digest(self.candidate["inputs"]),
            config=self.candidate["config"],
            commit=self.candidate["commit"],
            review_expires="2098-12-31",
            review_digest="d" * 64,
            capability_digest=digest(["capabilities"]),
            definitions={"knowledge/ontology.json": digest(["ontology"])},
        )
        expected = dict(
            review_expires=self.graph["review_expires"],
            queries={"x": "owner"},
            graph=digest(self.graph),
        )
        folder = self.root / "rendered" / "knowledge"
        folder.mkdir(parents=True)
        for k in ("ontology", "capabilities"):
            inv._store(folder / (k + ".json"), [k])
        values = {k: digest(k) for k in ("control", "serving", "harness", "connector")}
        for name in (
            "ai.control_plane.inventory.builds",
            "ai.control_plane.trust.builds",
        ):
            self.enterContext(patch(name, return_value=values))
        self.enterContext(patch.object(inv, "resource", return_value=self.address))
        self.body = inv.prepare(
            self.candidate, self.graph, expected, self.root, self.config, self.roots
        )
        self.proposal = inv._sign(
            self.keys["owner"], "inventory-proposal", self.account, self.end, self.body
        )
        self.observed = {"queries": {"x": "validator"}}
        self.enterContext(
            patch.object(inv.evidence, "definition", return_value={"synthetic": True})
        )
        self.ready = inv.bound(self.body, self.observed)
        self.receipt = dict(
            proposal=digest(self.proposal),
            inventory=digest(self.ready),
            seal=self.ready["seal"],
            observed=self.observed,
        )
        self.validated = inv._sign(
            self.keys["validator"], "readback", self.account, self.end, self.receipt
        )

    def test_pair_and_canonical_publication(self):
        ready, observed = inv.verify_pair(
            self.proposal,
            self.validated,
            self.account,
            self.roots,
            self.candidate,
            self.graph,
        )
        self.assertEqual((ready, observed), (self.ready, self.observed))
        for _ in range(2):
            inv.publish(
                self.root,
                ready,
                self.validated,
                self.keys["owner"],
                self.account,
                self.roots,
            )
        reader = AttestedReader(
            self.root, self.roots["owner"], self.roots["validator"], self.account
        )
        self.assertEqual(reader.load(ready["seal"]), (ready, observed))
        with self.assertRaises(PermissionError):
            inv.publish(
                self.root,
                ready,
                dict(self.validated, signature="0" * 128),
                self.keys["owner"],
                self.account,
                self.roots,
            )
        self.assertNotIn("OILGAS_PROD_CONSUMER_SVC", str(ready))

    def test_wrong_signer_and_proposal(self):
        for key, account, receipt in (
            ("owner", self.account, self.receipt),
            ("validator", "WRONG", self.receipt),
            ("validator", self.account, dict(self.receipt, proposal="e" * 64)),
            ("validator", self.account, dict(self.receipt, inventory="f" * 64)),
        ):
            proof = inv._sign(self.keys[key], "readback", account, self.end, receipt)
            with self.assertRaises((PermissionError, InvalidSignature)):
                inv.verify_pair(
                    self.proposal,
                    proof,
                    self.account,
                    self.roots,
                    self.candidate,
                    self.graph,
                )
        with self.assertRaises(PermissionError):
            inv.bound(self.body, dict(queries={"x": "owner"}))
        with self.assertRaises(PermissionError):
            inv.proposal(
                self.proposal,
                self.account,
                self.roots,
                dict(self.candidate, commit="d" * 40),
                self.graph,
            )
        with self.assertRaises(PermissionError):
            inv.proposal(
                self.proposal,
                self.account,
                dict(self.roots, custodian=self.roots["owner"]),
                self.candidate,
                self.graph,
            )

    def test_limited_caller_policy(self):
        for change in (
            dict(principal="TEST_CALLER"),
            dict(tenant="different"),
            dict(principal="OILGAS_VALIDATOR_SVC"),
            dict(expires="2099-01-01T00:00:00+00:00"),
            dict(scopes=["all"]),
            dict(scopes=[]),
            dict(scopes=["structured"] * 2),
        ):
            config = deepcopy(self.config)
            config["callers"][0].update(change)
            with self.assertRaises(PermissionError):
                inv.caller_policy(config, self.graph["review_expires"])
        with self.assertRaises(PermissionError):
            inv.caller_policy(self.config, "2098-12-01")

    def test_validator_reselection_keeps_consumer_rows(self):
        ready = dict(self.ready, graph=dict(self.graph, release="R0111"))
        entries = [
            ("fixture", scope, digest(self.ready["policy"]), ready["seal"])
            for scope in sorted(inv.SCOPES)
        ]
        commands = []

        def query(statement, params=None):
            commands.append((statement, params))
            if "ELIGIBLE_RELEASE" in statement:
                rows = [(ready["seal"],)]
            else:
                rows = entries
            return Mock(fetchall=lambda: rows)

        run = Mock(sql=query)
        with patch.object(inv.evidence, "_owner"):
            inv.select_validation(run, ready, self.config, self.account)
            writes = [
                (sql, values) for sql, values in commands if sql.startswith("update")
            ]
            self.assertEqual(len(writes), 2)
            self.assertTrue(all("lane='validation'" in sql for sql, _ in writes))
            self.assertEqual(writes[1][1][0], self.end)
            self.assertEqual(commands[-1][0], "commit")
            entries.append(entries[0])
            with self.assertRaises(PermissionError):
                inv.select_validation(run, ready, self.config, self.account)
            self.assertEqual(commands[-1][0], "rollback")

    def test_observed_snapshot_freeze_and_replay(self):
        from ai.release.bronze import register

        name = "OILGAS_BRONZE.VOLVE.TEST"
        fixture = dict(
            algorithm="test",
            local="a" * 64,
            loader="load",
            parsers="parse",
            input_manifest="input",
            documents="docs",
            relations={name: [3, 4, "schema", "files"]},
        )
        graph = dict(
            config=dict(source_snapshot="a" * 64, as_of="2026-12-16"),
            dependencies={name: []},
        )
        owner = dict(
            policies=dict(bronze=fixture),
            queries={"source/load": "a", "source/" + name: "b"},
        )
        validator = dict(
            policies=dict(bronze=fixture),
            queries={"source/load": "c", "source/" + name: "d"},
        )
        frozen = []

        def sql(statement, params):
            if statement.startswith("insert"):
                frozen.append((True, params[1], "protected"))
            return Mock(fetchall=lambda: frozen)

        run = Mock(role="OILGAS_RELEASE_OWNER", sql=sql)
        register(run, graph, owner, validator)
        register(run, graph, owner, validator)
        self.assertEqual(len(frozen), 1)
        with self.assertRaises(PermissionError):
            register(run, graph, owner, owner)
        frozen.append(frozen[0])
        with self.assertRaises(PermissionError):
            register(run, graph, owner, validator)

    def test_encrypted_receipt_transfer_and_wrong_recipient(self):
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from ai.release.handoff import DBT, REPORTS, encode, decode

        key = X25519PrivateKey.generate()
        recipient = key.public_key().public_bytes_raw()
        payload = {
            name: b'{"synthetic":"private-runner-path"}' for name in DBT + REPORTS
        }
        identity = digest(self.candidate)
        encrypted = encode(payload, identity, recipient)
        self.assertNotIn(b"private-runner-path", encrypted)
        self.assertEqual(payload, decode(encrypted, identity, key))
        with self.assertRaises(InvalidTag):
            decode(encrypted, "b" * 64, key)
        with self.assertRaises(InvalidTag):
            decode(encrypted, identity, X25519PrivateKey.generate())
        with self.assertRaises(InvalidTag):
            decode(encrypted[:-1] + bytes([encrypted[-1] ^ 1]), identity, key)
        with self.assertRaises(ValueError):
            encode(dict(payload, profile=b"{}"), identity, recipient)

    def test_entitlement_isolation(self):
        base = "OILGAS_GOLD_PROD."
        schema = base + "KNOWLEDGE_R0111."
        ai = base + "AI_R0111."
        inventory = {
            schema + "APPROVED_DOCUMENT_REVISIONS": "VIEW",
            schema + "GLOSSARY": "TABLE",
            ai + "ORIGINALS": "STAGE",
            ai + "AGENT": "CORTEX_AGENT",
            ai + "DOMAIN": "SEMANTIC_VIEW",
        }
        for scope in ("OPERATIONS", "COMPLETIONS", "KNOWLEDGE"):
            inventory[ai + scope + "_DOC_SEARCH"] = "CORTEX_SEARCH_SERVICE"
            inventory[schema + scope + "_DOC_SOURCE"] = "TABLE"
        graph = dict(
            environment="PROD",
            release="R0111",
            inventory=inventory,
            build="fixture",
            dependencies={k: [] for k in inventory},
        )
        public = permissions(graph, CONSUMER)
        audit = permissions(graph, VALIDATOR)
        self.assertLess(public, audit)
        self.assertIn(("READ", "STAGE", ai + "ORIGINALS"), public)
        for role in (DOCS, STRUCTURED):
            scoped = permissions(graph, role)
            self.assertFalse(any(g[1] in ("STAGE", "AGENT") for g in scoped))
            self.assertEqual(
                ("SELECT", "VIEW", schema + "APPROVED_DOCUMENT_REVISIONS") in scoped,
                role == DOCS,
            )
            self.assertEqual(
                ("SELECT", "SEMANTIC VIEW", ai + "DOMAIN") in scoped, role == STRUCTURED
            )
