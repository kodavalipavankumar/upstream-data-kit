from unittest import TestCase
from dataclasses import replace
from copy import deepcopy
from ops.observe import parse_agent, VerifiedQuery
from ai.release.snapshot import digest
from ai.ci.semantic import Target


class Proof(TestCase):
    def setUp(self):
        self.obj = {
            "content": [
                {"type": "text", "text": "private prose"},
                {
                    "type": "tool_use",
                    "tool_use": {
                        "name": "execute",
                        "type": "system_execute_sql",
                        "tool_use_id": "tool1",
                        "input": {"sql": "select 3"},
                    },
                },
                {
                    "type": "tool_result",
                    "tool_result": {
                        "name": "execute",
                        "type": "system_execute_sql",
                        "tool_use_id": "tool1",
                        "status": "success",
                        "content": [
                            {
                                "type": "json",
                                "json": {
                                    "query_id": "00001234-1234-1234-1234-123456789abc",
                                    "sql": "select 3",
                                    "result_set": {
                                        "resultSetMetaData": {
                                            "numRows": 1,
                                            "partition": 0,
                                        },
                                        "data": [["3"]],
                                    },
                                },
                            }
                        ],
                    },
                },
            ]
        }
        self.truth = VerifiedQuery(
            "00001234-1234-1234-1234-123456789abc",
            digest("select 3"),
            digest([["3"]]),
            1,
            "READER",
            "R0001",
            "case1",
        )

    def check(self, obj):
        return parse_agent(
            obj,
            target=Target("DEV", "R0001"),
            role="READER",
            request="case1",
            allowed={"execute": "system_execute_sql"},
            verify_query=lambda key: self.truth,
        )

    def test_sanitized(self):
        result = self.check(self.obj)
        self.assertEqual(result["tools"][0]["queries"][0]["rows"], 1)
        self.assertNotIn("private prose", str(result))
        self.assertNotIn("select 3", str(result))

    def test_wrong_binding(self):
        for name, value in [
            ("role", "OTHER"),
            ("request", "case2"),
            ("rows_hash", "bad"),
            ("sql_hash", "bad"),
            ("release", "R0002"),
        ]:
            self.truth = replace(self.truth, **{name: value})
            with self.assertRaises(PermissionError):
                self.check(self.obj)
            self.setUp()

    def test_incomplete(self):
        for mode in (
            "omit",
            "duplicate",
            "truncated",
            "mismatch",
            "client",
            "warning",
            "unknown",
        ):
            obj = deepcopy(self.obj)
            items = obj["content"]
            if mode == "omit":
                items.pop()
            if mode == "duplicate":
                items += items[1:]
            if mode == "truncated":
                items[-1]["tool_result"]["content"][0]["json"]["result_set"][
                    "data"
                ] = []
            if mode == "mismatch":
                items[-1]["tool_result"]["tool_use_id"] = "old"
            if mode == "client":
                items[1]["tool_use"]["client_side_execute"] = True
            if mode == "warning":
                obj["warnings"] = [{"code": "tool_inaccessible"}]
            if mode == "unknown":
                items[1]["tool_use"]["type"] = "unapproved"
            with self.assertRaises((ValueError, PermissionError)):
                self.check(obj)
