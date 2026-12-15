"""Synthetic corruption tests for persisted nested SQL. No runtime credit."""

import unittest
from copy import deepcopy
from ops.traces import thread_tables, read_child


class ThreadEvidence(unittest.TestCase):
    def setUp(self):
        use = dict(name="system_execute_sql", tool_use_id="tx")
        self.payload = dict(
            request_id="child",
            subagent_thread_id=22,
            subagent_message_id=9,
            text="result",
            tool_uses=[use],
            sql_sources=[dict(query_id="q", tool_use_id="tx")],
        )
        self.data = dict(
            resultSetMetaData=dict(numRows=1, rowType=[{"name": "value"}]),
            statementHandle="q",
            data=[[None]],
        )
        row = dict(query_id="q", result_set=self.data, sql="select null")
        result = dict(**use, status="success", content=[dict(type="json", json=row)])
        self.blocks = [
            dict(type="tool_use", tool_use=deepcopy(use)),
            dict(type="tool_result", tool_result=result),
            dict(type="text", text="result"),
        ]
        self.message = dict(
            message_id=9,
            role="assistant",
            request_id="child-assistant",
            message_payload=dict(
                status="completed", role="assistant", content=self.blocks
            ),
        )
        self.receipt = dict(
            thread="22",
            message=9,
            child="child",
            query="read",
            sql=dict(metadata=dict(thread_id=22), messages=[self.message]),
        )

    def test_preserve_null(self):
        row = thread_tables(self.payload, self.receipt)["q"]
        self.assertIsNone(row["result_set"]["data"][0][0])

    def test_reject_replay(self):
        for patch in (
            dict(thread="31"),
            dict(child="different"),
            dict(message=3),
            dict(query=""),
            dict(rest={}),
        ):
            with self.assertRaises(ValueError):
                thread_tables(self.payload, {**self.receipt, **patch})
        self.message["request_id"] = "replacement-assistant"
        with self.assertRaises(ValueError):
            thread_tables(self.payload, self.receipt)

    def test_reject_partial(self):
        for patch in (
            dict(data=[]),
            dict(statementHandle="different"),
            dict(data=[["a", "b"]]),
        ):
            original = deepcopy(self.data)
            self.data.update(patch)
            with self.assertRaises(ValueError):
                thread_tables(self.payload, self.receipt)
            self.data.update(original)

    def test_reject_content_or_id_changes(self):
        for patch in (dict(text="other"), dict(sql_sources=[]), dict(tool_uses=[])):
            with self.assertRaises(ValueError):
                thread_tables({**self.payload, **patch}, self.receipt)
        self.blocks.append(self.blocks[0])
        with self.assertRaises(ValueError):
            thread_tables(self.payload, self.receipt)

    def test_no_privileged_read_or_untrusted_identifier(self):
        for role, child in (("ACCOUNTADMIN", 22), ("OILGAS_VALIDATOR", "2) or (1")):
            run = type("Run", (), {"role": role})()
            with self.assertRaises(PermissionError):
                read_child(run, {**self.payload, "subagent_thread_id": child})

    def test_citation_chain(self):
        from ops.traces import citation_proof

        h = "a" * 64
        title = f"Depth | document=depth | revision=v1 | location=paragraph 1 | sha256={h} | chunk={h}"
        doc = dict(doc="depth", revision="v1", content_hash=h, scope="knowledge")
        hit = dict(doc_id="depth", text="Measured depth", doc_title=title)
        annotation = dict(**hit, search_result_id="r", type="cortex_search_citation")
        self.blocks[-1]["annotations"] = [annotation]
        selected = dict(id="r", search_service_name="scope_knowledge", **hit)
        part = dict(json=dict(search_results=[selected]))
        self.blocks.append(
            dict(
                type="tool_result",
                tool_result=dict(
                    name="scope_knowledge", status="success", content=[part]
                ),
            )
        )
        reply = {"answer": {"content": [deepcopy(self.blocks[-2])]}}
        self.assertEqual(citation_proof(reply, self.receipt, [doc])[0]["chunk"], h)
        for changed in (
            dict(scope="completions"),
            dict(revision="v2"),
            dict(content_hash="b" * 64),
        ):
            with self.assertRaises(ValueError):
                citation_proof(reply, self.receipt, [{**doc, **changed}])
        selected["text"] = "Changed"
        with self.assertRaises(ValueError):
            citation_proof(reply, self.receipt, [doc])
        reply["answer"]["content"] = []
        with self.assertRaises(ValueError):
            citation_proof(reply, self.receipt, [doc])
