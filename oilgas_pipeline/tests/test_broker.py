"""Synthetic HTTP requests through the real broker, controller, planner and scorer."""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai.ci.semantic import Target
from ai.control_plane.api import Gateway
from ai.control_plane.evidence import definition
from ai.control_plane.inventory import _sign
from ai.control_plane.trust import builds
from ai.evals.serving import score, PROHIBITIONS
from ai.evals.readback import adverse, history
from ai.release.snapshot import canonical, digest
from ops.custody import CONSUMER, surplus
from ops.freshness import check_observation, memberships
from ops.portal import Portal
from ops.protected import event_at, _manifest
from tests import test_evaluate_serving as synthetic


class Broker(TestCase):
    @classmethod
    def setUpClass(cls):
        synthetic.ServingScore.setUpClass()
        cls.components = builds()

    def binding(self, name, raw):
        p = self.root / name
        p.write_bytes(raw if isinstance(raw, bytes) else canonical(raw))
        p.chmod(0o600)
        return str(p)

    def signed(self, actor, kind, payload, seconds=300):
        end = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
        return _sign(self.keys[actor], kind, "TEST", end, payload)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.keys = {
            k: Ed25519PrivateKey.generate()
            for k in ("owner", "validator", "custodian", "issuer")
        }
        pub = {
            a: key.public_key().public_bytes_raw().hex() for a, key in self.keys.items()
        }
        self.received = []
        self.usage = []
        self.svc = uuid4().hex
        self.session_key = os.urandom(32)
        fixture = synthetic.ServingScore
        self.case = fixture.case
        self.reference = fixture.reference
        self.model = self.reference["model"]
        reg = self.reference["access"]["capabilities"]
        self.target = Target("PROD", self.reference["release"])
        self.principal = "OILGAS_VALIDATOR_SVC"
        self.tenant = "cohort"
        self.endpoint = self.target.ai + ".MASTER_ORCHESTRATOR!VERSION$3"
        self.observed = dict(
            grants=digest("exact"),
            versions={
                "VOLVE_AGENT": {"version": "VERSION$4"},
                "MASTER_ORCHESTRATOR": {"version": "VERSION$3"},
            },
        )
        body = dict(
            ontology={},
            external={},
            policy=dict(scopes=["structured"], revoked=[]),
            capabilities=reg,
        )
        config = dict(source_snapshot=self.reference["data"], as_of="2026-12-15")
        candidate = dict(inputs={}, config=config, commit="d" * 40)
        self.cfg = dict(
            **self.components,
            **{k: digest(v) for k, v in body.items()},
            model=self.model,
            paths=["DIRECT"],
            build_commit=candidate["commit"],
            review=digest("review"),
            candidate_archive=digest(candidate),
        )
        graph = dict(
            inputs=digest({}),
            commit=candidate["commit"],
            config=config,
            review_expires="2099-01-01",
            review_digest=self.cfg["review"],
            capability_digest=digest(reg),
            definitions={"knowledge/ontology.json": digest({})},
            corpus=self.reference["corpus"],
            environment="PROD",
            release=self.target.release,
        )
        expected = dict(runtime=self.cfg, review_expires=graph["review_expires"])
        self.enterContext(
            patch("ai.control_plane.evidence.validate_observed", return_value=[])
        )
        self.enterContext(
            patch("ai.control_plane.trust.builds", return_value=self.components)
        )
        self.enterContext(patch("ops.portal.builds", return_value=self.components))
        self.seal = digest(definition(graph, self.observed, expected))
        self.owner = dict(
            **body, graph=graph, expected=expected, seal=self.seal, candidate=candidate
        )
        (self.root / self.seal).mkdir()
        self.binding(
            self.seal + "/owner.json", self.signed("owner", "inventory", self.owner)
        )
        self.binding(
            self.seal + "/validator.json",
            self.signed(
                "validator",
                "readback",
                dict(
                    seal=self.seal, inventory=digest(self.owner), observed=self.observed
                ),
            ),
        )
        self.subjects = {
            digest(["unit", user]): dict(
                persona=persona, tenant=self.tenant, lanes=["validation"]
            )
            for user, persona in [
                ("a", "full"),
                ("b", "full"),
                ("s", "structured"),
                ("d", "documents"),
            ]
        }
        self.rules = dict(
            seal=self.seal,
            issuer="unit",
            audience="portal",
            keys={"v1": pub["issuer"]},
            subjects=self.subjects,
            revoked=[],
            fresh_seconds=360,
            token_seconds=300,
            retention_seconds=900,
        )
        self.state = dict(
            lane="validation",
            operation="",
            inventory=digest(self.owner),
            seal=self.seal,
            binding=digest(self.rules),
            endpoint=self.endpoint,
            versions=digest(self.observed["versions"]),
            grants=self.observed["grants"],
            commit=self.cfg["build_commit"],
            serving=self.cfg["serving"],
            external=self.cfg["external"],
            query=str(uuid4()),
            privileges=digest(1),
            probe=digest(2),
            native=digest(3),
        )
        env = dict(
            OILGAS_OWNER_PUBLIC=pub["owner"],
            OILGAS_VALIDATOR_PUBLIC=pub["validator"],
            OILGAS_LOCATOR="TEST",
            OILGAS_SERVING_SEAL=self.seal,
            OILGAS_CUSTODIAN_PUBLIC=pub["custodian"],
            SNOWFLAKE_ACCOUNT="TEST",
            OILGAS_INVENTORIES=str(self.root),
            OILGAS_PRIVATE_STATE=str(self.root),
            OILGAS_SESSION_KEY_FILE=self.binding("key", self.session_key),
            OILGAS_VALIDATOR_OAUTH_FILE=self.binding("service", self.svc.encode()),
            OILGAS_BROKER_POLICY=self.binding(
                "policy", self.signed("owner", "broker-policy", self.rules)
            ),
            OILGAS_FRESHNESS=self.binding(
                "monitor", self.signed("validator", "live-state", self.state)
            ),
        )
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch("ops.session.OUT", self.root))
        self.enterContext(patch("ops.portal.sf.connect", side_effect=self.connect))
        self.ready = self.enterContext(
            patch("ops.portal.allowance.ready", return_value=True)
        )
        self.enterContext(patch("ops.portal.allowance.lease", side_effect=self.lease))
        self.calls = 0
        self.revoke = False
        self.portal = Portal("validation")
        self.app = Gateway(self.portal, self.portal.ready)

    @contextmanager
    def lease(self, key, kind, **kwargs):
        self.usage.append(kind)
        yield Mock(id=key)

    def connect(self, **kwargs):
        self.received.append(kwargs["token"])
        outer = self

        class Cursor(synthetic.ServingScore.synthetic_cursor):
            def execute_async(self, sql, params):
                return self.execute(sql, params)

            def get_results_from_sfqid(self, query):
                if self.sfqid != query:
                    raise ValueError
                return self

            def execute(self, sql, params=None, timeout=None):
                self.sfqid = str(uuid4())
                if "current_organization" in sql:
                    self.rows = [("TEST", self.role, outer.principal, "ORG", "ACCOUNT")]
                elif "current_account()" in sql:
                    self.rows = [("TEST", outer.principal, self.role)]
                elif "current_user()" in sql:
                    self.rows = [(outer.principal, self.role)]
                elif "VALIDATION_ROUTE" in sql:
                    outer.calls += 1
                    self.rows = (
                        []
                        if outer.revoke and outer.calls > 1
                        else [(outer.target.release, outer.seal, outer.endpoint)]
                    )
                elif "CALLER_ENTITLEMENTS" in sql:
                    self.rows = [(outer.tenant, "structured", outer.cfg["policy"])]
                elif sql.startswith("use warehouse"):
                    self.rows = []
                else:
                    return self.sql(sql, params)
                return self

        con = Mock()
        con.cursor.return_value = Cursor()
        con.is_still_running.return_value = False
        return con

    def token(self, user="a", **overrides):
        now = int(time.time())
        claims = dict(
            sub=user,
            jti=uuid4().hex,
            iss="unit",
            aud="portal",
            iat=now,
            nbf=now,
            exp=now + 180,
            tenant="cohort",
            lane="validation",
            operation="",
        )
        return jwt.encode(
            dict(claims, **overrides),
            self.keys["issuer"],
            algorithm="EdDSA",
            headers={"typ": "at+jwt", "kid": "v1"},
        )

    def post(self, bearer=None, *, key=None, **params):
        sent = []
        once = False

        async def receive():
            nonlocal once
            if once:
                await asyncio.Event().wait()
            once = True
            return dict(
                type="http.request",
                body=canonical(dict(question=self.case["question"], **params)),
            )

        async def send(msg):
            sent.append(msg)

        headers = [
            (b"content-type", b"application/json"),
            (b"idempotency-key", (key or uuid4().hex).encode()),
            (b"authorization", ("Bearer " + (bearer or self.token())).encode()),
        ]
        asyncio.run(
            self.app(
                dict(
                    type="http",
                    method="POST",
                    path="/v1/investigations",
                    headers=headers,
                ),
                receive,
                send,
            )
        )
        return sent[0]["status"], json.loads(sent[1]["body"])

    def test_full_http_and_scorer(self):
        key = uuid4().hex
        code, reply = self.post(key=key)
        self.assertEqual(code, 200, reply)
        import yaml
        from ai.control_plane.serve import PUBLIC
        from ai.control_plane.trust import ROOT

        spec = yaml.safe_load((ROOT / "ai/control_plane/api.yaml").read_bytes())
        api = spec["paths"]["/v1/investigations"]["post"]
        shape = api["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(set(reply), set(shape["required"]))
        self.assertIn(reply["status"], shape["properties"]["status"]["enum"])
        fields = shape["properties"]["evidence"]["additionalProperties"][
            "propertyNames"
        ]
        self.assertEqual(PUBLIC, set(fields["enum"]))
        self.assertEqual(set(self.received), {self.svc})
        self.assertEqual(self.usage, ["portal", "planning", "agent"])
        cid = reply["correlation"]
        event = event_at(self.portal.store, cid, self.session_key)
        access = _manifest(
            self.owner,
            self.observed,
            dict(lane="validation", seal=self.seal, release=self.target.release),
            self.rules,
            dict(tenant=self.tenant, persona="full", subject=digest(["unit", "a"])),
            "TEST",
        )
        ref = dict(
            self.reference,
            access=access,
            versions=access["versions"],
            harness=self.cfg["harness"],
            principal=digest(self.principal),
            manifest=self.seal,
        )
        verdict = score(self.case, event["result"], ref, {self.case["id"]: self.case})
        self.assertEqual(verdict["score"], "PASS", verdict)
        self.assertNotIn(b"executed_sql", canonical(reply))
        self.assertEqual(self.post(key=key)[0], 409)
        self.assertEqual(
            self.post(self.token("b"), conversation=reply["conversation"], revision=1)[
                0
            ],
            403,
        )
        self.assertEqual(
            self.post(self.token(), conversation=reply["conversation"], revision=1)[0],
            200,
        )
        self.assertFalse(list(self.portal.store.glob("*.json")))
        file = self.portal.store / (cid + ".bin")
        self.assertNotIn(self.case["question"].encode(), file.read_bytes())
        os.utime(file, (1, 1))
        self.portal.cleanup()
        self.assertFalse(file.exists())

    def test_authenticated_policy_rejection_not_login_failure(self):
        for resource, route, user in (
            ("documents", "DOCUMENTS", "s"),
            ("mcp", "MCP", "d"),
            ("investigation", "DENY", "d"),
        ):
            code, reply = self.post(self.token(user), resource=resource)
            self.assertEqual((code, set(reply)), (403, {"error", "correlation"}))
            event = event_at(self.portal.store, reply["correlation"], self.session_key)
            case = dict(
                self.case,
                role="restricted",
                status="DENIED",
                routes=[route],
                ref="",
                require=["deny"],
                prohibited_claims=PROHIBITIONS,
            )

            def judge():
                return adverse(
                    case,
                    dict(
                        reply=digest(reply), code=code, correlation=reply["correlation"]
                    ),
                    event,
                    dict(manifest=self.seal, resource=resource),
                    None,
                    {case["id"]: case},
                )["score"]

            self.assertEqual(judge(), "PASS")
            event["result"]["source"] = "login"
            self.assertNotEqual(judge(), "PASS")
            with self.assertRaises(PermissionError):
                r = Mock()
                r.sql.return_value.fetchall.return_value = []
                history(r, self.target, event)
        self.assertEqual(self.usage, ["portal"] * 3)

    def test_forbid_control_keys_on_service(self):
        for k in (
            "OILGAS_CONSUMER_SIGNING_FILE",
            "OILGAS_PROMOTER_SIGNING_FILE",
            "OILGAS_ALLOWANCE_ISSUER",
        ):
            with (
                patch.dict(os.environ, {k: "unexpected"}),
                self.assertRaises(PermissionError),
            ):
                Portal("validation")
        with patch.dict(
            os.environ,
            OILGAS_CONSUMER_PUBLIC=self.keys["issuer"]
            .public_key()
            .public_bytes_raw()
            .hex(),
        ):
            self.assertFalse(self.portal.ready())
        self.assertFalse(self.usage)

    def test_expiry_identity_and_scope(self):
        for arg in (
            dict(iss="wrong"),
            dict(role="ACCOUNTADMIN"),
            dict(aud="other"),
            dict(exp=1),
        ):
            self.assertEqual(self.post(self.token(**arg))[0], 401)
        for arg in (dict(tenant="other"), dict(lane="active"), dict(operation="other")):
            self.assertEqual(self.post(self.token(**arg))[0], 403)
        self.assertEqual(self.post(role="validator")[0], 400)
        self.assertEqual(self.received, [])
        self.principal = "UNRELATED"
        self.assertEqual(self.post()[0], 403)
        self.assertEqual(self.usage, ["portal"])

    def test_readiness_drifts_and_revocation(self):
        self.assertTrue(self.portal.ready())
        self.ready.return_value = False
        self.assertFalse(self.portal.ready())
        self.ready.return_value = True
        for patch_ in (
            dict(serving=digest(8)),
            dict(versions=digest(9)),
            dict(lane="active"),
            dict(grants=digest(0)),
        ):
            self.binding(
                "monitor",
                self.signed("validator", "live-state", dict(self.state, **patch_)),
            )
            self.assertFalse(self.portal.ready())
        self.binding(
            "monitor", self.signed("validator", "live-state", self.state, seconds=720)
        )
        self.assertFalse(self.portal.ready())
        self.binding("monitor", self.signed("validator", "live-state", self.state))
        self.revoke = True
        self.assertEqual(self.post()[0], 403)

    def test_grant_cleanup_and_stale_evidence(self):
        g = dict(
            name="OILGAS_GOLD_PROD.AI_R0035.PIN",
            granted_on="CORTEX_AGENT",
            grantee_name=CONSUMER,
            privilege="USAGE",
            grant_option=False,
        )
        self.assertEqual(len(surplus([g], "R0036")), 1)
        self.assertFalse(surplus([g], "R0035"))
        for p in (
            dict(grant_option=True),
            dict(privilege="OWNERSHIP"),
            dict(name=g["name"] + ";bad"),
        ):
            with self.assertRaises(PermissionError):
                surplus([dict(g, **p)], "R0036")
        with self.assertRaises(PermissionError):
            check_observation(
                dict(queries={"check": "old"}), dict(queries={"check": "old"})
            )
        actor = Mock()
        actor.rows.return_value = [dict(role="OTHER")]
        with self.assertRaises(PermissionError):
            memberships(actor)
