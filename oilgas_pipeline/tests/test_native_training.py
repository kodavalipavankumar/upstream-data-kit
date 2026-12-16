"""Local transport contract tests only. No provider access or serving proof."""

from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch
import yaml

from ai.ci.semantic import Target
from ai.mcp import native
from ai.release.snapshot import digest
from ops.lab import comparison_views
from ops.native import project, sense_usage
from ops.account import comparison


class NativeTraining(unittest.TestCase):
    def setUp(self):
        self.t = Target("PROD", "R0010")
        self.run = Mock(role="OILGAS_VALIDATOR")
        self.hold = Mock()
        self.bound = dict(
            agent=native.AGENT,
            server=self.t.db + ".EXTERNAL_R0010.TRAINING_MCP",
            model="m",
            version="VERSION$3",
            contract=digest("approved"),
            deployment=digest("provider"),
            query="readback",
            server_query="server",
        )
        self.use = dict(
            type="server_mcp",
            name="prod_training_lookup_glossary",
            tool_use_id="use",
            mcp_server_fqn=self.bound["server"],
            client_side_execute=False,
            input={"term": "TVD"},
        )
        self.answer = dict(
            type="server_mcp",
            name=self.use["name"],
            tool_use_id="use",
            status="success",
            content=[{"type": "json", "json": {"result": "True vertical depth"}}],
        )

    def submit(
        self, use=None, result=None, params=None, model="m", provider="provider"
    ):
        body = dict(
            metadata={"orchestration_model": model},
            request_id=provider,
            status="completed",
            content=[
                {"type": "tool_use", "tool_use": use or self.use},
                {"type": "tool_result", "tool_result": result or self.answer},
            ],
        )
        self.run.sql.return_value.fetchone.return_value = (json.dumps(body),)
        with patch("ai.mcp.native.readback", return_value=self.bound):
            return native.native(
                self.run,
                self.t,
                "lookup_glossary",
                params or {"term": "TVD"},
                hold=self.hold,
                policy={"deployment": self.bound["deployment"]},
            )

    def test_exact_contract_and_timeout(self):
        with self.assertRaises(PermissionError):
            self.submit(params={"term": "other"})
        self.run.sql.assert_not_called()
        result = self.submit()
        self.assertEqual(result["provider_request"], "provider")
        self.assertEqual(result["tools"][0]["input"], digest({"term": "TVD"}))
        self.assertIn(
            "EXTERNAL_R0010.EXTERNAL_TRAINING_AGENT!VERSION$3",
            self.run.sql.call_args.kwargs["params"][0],
        )
        error = dict(
            self.answer,
            status="error",
            content=[{"type": "json", "json": {"error": {"code": 504}}}],
        )
        self.assertEqual(self.submit(result=error)["status"], "TIMEOUT")
        self.assertEqual(self.submit(result=error)["tools"][0]["status"], "timeout")
        error["content"][0]["json"]["error"]["code"] = 403
        with self.assertRaises(PermissionError):
            self.submit(result=error)

    def test_fake_result_cross_scope_identity_and_wrong_model(self):
        for bad in (
            dict(model="other"),
            dict(provider=None),
            dict(result=dict(self.answer, tool_use_id="wrong")),
            dict(use=dict(self.use, mcp_server_fqn="other")),
            dict(use=dict(self.use, input={"term": "MD"})),
            dict(
                result=dict(
                    self.answer,
                    content=[{"type": "json", "json": {"result": "foreign text"}}],
                )
            ),
        ):
            with self.assertRaises(PermissionError):
                self.submit(**bad)

    def test_restricted_grants_and_actual_metadata_required(self):
        role = self.run.role
        self.assertFalse(native.grants(self.t, "OILGAS_PROD_DEPLOY"))
        self.assertFalse(native.grants(self.t, "OILGAS_DOCS_ONLY"))
        rights = native.grants(self.t, role)
        self.assertIn(("USAGE", "EXTERNAL MCP SERVER", self.bound["server"]), rights)
        self.assertTrue(all(p in {"MONITOR", "USAGE"} for p, _, _ in rights))
        spec = native.specification(self.t, "m")
        expected = dict(self.bound, roles=[role], spec=digest(spec))
        server = dict(
            name="TRAINING_MCP",
            database_name=self.t.db,
            schema_name="EXTERNAL_R0010",
            display_name="PROD training",
            url="training",
            api_integration=native._name(self.t),
        )
        version = dict(
            is_default=True, name=self.bound["version"], agent_spec=yaml.safe_dump(spec)
        )
        with (
            patch("ai.mcp.native._binding", return_value=expected),
            patch("ai.mcp.native.resource", return_value="training"),
        ):
            self.run.rows.side_effect = [[server], [version]]
            response = native.readback(self.run, self.t, self.bound)
            self.assertEqual(response["spec"], digest(spec))
            self.assertTrue(
                all(c.args[0].startswith("show ") for c in self.run.rows.call_args_list)
            )
            self.run.rows.side_effect = [[dict(server, url="foreign")]]
            with self.assertRaises(PermissionError):
                native.readback(self.run, self.t, self.bound)
            incorrect = deepcopy(version)
            incorrect["agent_spec"] = "{}"
            self.run.rows.side_effect = [[server], [incorrect]]
            with self.assertRaises(PermissionError):
                native.readback(self.run, self.t, self.bound)

    def test_fresh_delivery_and_conditional_sense(self):
        t = Target("DEV", "R0011")
        self.assertEqual(len(comparison_views(t)), 18)
        self.assertEqual(sum(k.startswith("models/") for k in project(t)), 18)
        ddl = "\n".join(comparison(t))
        self.assertIn("CREATE DBT PROJECT", ddl)
        self.assertIn("MANUAL_R0011", ddl)
        with self.assertRaises(PermissionError):
            sense_usage(self.run, t, self.hold)
        self.run.role = "OILGAS_COST_READER"
        self.run.sql.return_value.fetchall.return_value = []
        evidence = sense_usage(self.run, t, self.hold)
        self.assertEqual(evidence["publication"], "UNKNOWN")
        self.assertIsNone(evidence["metered_credits"])
        self.assertEqual(evidence["history"], "NO_MATCHING_ROWS")
