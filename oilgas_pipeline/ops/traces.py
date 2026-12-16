"""Verify nested router output with role-scoped Snowflake monitoring and query history."""

import re
import json
from hashlib import sha256

from ai.release.snapshot import digest


def scan_result(run, query, columns, shown):
    """Same-user readback for complete child results. Never rerun generated SQL."""
    from collections import Counter

    if (
        not re.fullmatch("[0-9a-f-]{36}", query)
        or not columns
        or len(set(columns)) != len(columns)
    ):
        raise ValueError("invalid result binding")
    cur = run.sql("select * from table(result_scan(%s))", params=(query,))
    if [d[0].upper() for d in cur.description] != columns:
        raise ValueError("result columns")

    def normalize(rows):
        return Counter(
            tuple(None if cell is None else str(cell) for cell in row) for row in rows
        )

    if normalize(cur.fetchmany(len(shown) + 1)) != normalize(shown) or not cur.sfqid:
        raise ValueError("result readback mismatch")
    return cur.sfqid


def monitor_sql(t, name):
    if not re.fullmatch("[A-Z0-9_]+", name):
        raise ValueError("agent")
    return f"""select timestamp,trace:trace_id::string as trace_id,record:name::string as event,
      record_attributes:"request_id"::string as request_id,
      record_attributes:"snow.ai.observability.agent.request_id"::string as agent_request,
      record_attributes:"snow.ai.observability.object.version.name"::string as version_name,
      resource_attributes:"snow.session.role.primary.name"::string as principal_role,
      resource_attributes:"snow.user.name"::string as principal,
      record_attributes:"snow.ai.observability.agent.tool.sql_execution.query_id"::string as sql_id,
      record_attributes:"snow.ai.observability.agent.tool.sql_execution.result.num_rows"::int as nrows,
      record_attributes:"snow.ai.observability.agent.tool.sql_execution.status.code"::string as status,
      record_attributes:"snow.ai.observability.agent.tool.semantic_context.semantic_model"::string as semantic_view
     from table(snowflake.local.get_ai_observability_events('{t.db}','AI_{t.release}','{name}','CORTEX AGENT'))
     where timestamp > dateadd(hour,-2,current_timestamp()) order by timestamp desc limit 5000"""


def read_child(run, payload):
    """Fetch just the requested child as the original caller. Never execute returned SQL."""
    tid = str(payload["subagent_thread_id"])
    if not re.fullmatch(r"[1-9][0-9]{0,18}", tid) or run.role not in {
        "OILGAS_VALIDATOR",
        "OILGAS_DEV_VALIDATOR",
        "OILGAS_PROD_CONSUMER",
    }:
        raise PermissionError("thread identity")
    raw = run.sql(f"select snowflake.cortex.thread_messages({tid})").fetchone()[0]
    doc = json.loads(raw) if isinstance(raw, str) else raw
    if str(doc["metadata"]["thread_id"]) != tid:
        raise ValueError("thread mismatch")
    (entry,) = [
        m for m in doc["messages"] if m["message_id"] == payload["subagent_message_id"]
    ]
    body = entry["message_payload"]
    if isinstance(body, str):
        body = json.loads(body)
    body["content"] = [
        b
        for b in body["content"]
        if b["type"] in {"tool_use", "tool_result", "text", "table", "chart"}
    ]
    entry["message_payload"] = body
    return dict(
        thread=tid,
        message=entry["message_id"],
        child=payload["request_id"],
        query=run.cur.sfqid,
        sql={"metadata": {"thread_id": int(tid)}, "messages": [entry]},
    )


def thread_tables(payload, evidence):
    """Validate the delegated request against the persisted message and tool IDs."""
    doc = evidence["sql"]
    if (
        not evidence["query"]
        or evidence["child"] != payload["request_id"]
        or evidence["message"] != payload["subagent_message_id"]
        or str(doc["metadata"]["thread_id"]) != str(payload["subagent_thread_id"])
        or str(evidence["thread"]) != str(payload["subagent_thread_id"])
        or ("rest" in evidence and evidence["rest"] != doc)
    ):
        raise ValueError("different thread")
    (message,) = [x for x in doc["messages"] if x["message_id"] == evidence["message"]]
    body = message["message_payload"]
    if (
        message["role"] != "assistant"
        or message["request_id"] != payload["request_id"] + "-assistant"
        or body["status"] != "completed"
        or body["role"] != "assistant"
    ):
        raise ValueError("child message")
    blocks = body["content"]
    if "".join(x["text"] for x in blocks if x["type"] == "text") != payload.get(
        "text", ""
    ):
        raise ValueError("child response changed")

    def keyed(items):
        mapping = {x["tool_use_id"]: x["name"] for x in items}
        if len(items) != len(mapping) or not all(mapping):
            raise ValueError("duplicate tool identity")
        return mapping

    uses = [x["tool_use"] for x in blocks if x["type"] == "tool_use"]
    results = [x["tool_result"] for x in blocks if x["type"] == "tool_result"]
    if not keyed(uses) == keyed(results) == keyed(payload.get("tool_uses", [])):
        raise ValueError("disconnected call")
    out = {}
    for result in results:
        if result["name"] != "system_execute_sql":
            continue
        if result["status"] != "success":
            raise ValueError("failed SQL")
        (row,) = [x["json"] for x in result["content"] if x["type"] == "json"]
        if not row.get("query_id") or not row.get("result_set"):
            raise ValueError("unexecuted or incomplete SQL")
        qid = row["query_id"]
        data = row["result_set"]
        meta = data["resultSetMetaData"]
        # The SQL API omits data for empty results. Require two independent zero counts below.
        if "data" not in data and type(meta["numRows"]) is int and meta["numRows"] == 0:
            data = dict(data, data=[])
        if (
            not qid
            or qid in out
            or data["statementHandle"] != qid
            or meta["numRows"] != len(data["data"])
            or not meta["rowType"]
            or any(len(r) != len(meta["rowType"]) for r in data["data"])
            or not row["sql"].strip()
        ):
            raise ValueError("partial or replayed SQL")
        out[qid] = dict(
            result_set=data, tool_use_id=result["tool_use_id"], sql=row["sql"]
        )
    if sorted((q, r["tool_use_id"]) for q, r in out.items()) != sorted(
        (s["query_id"], s["tool_use_id"]) for s in payload.get("sql_sources", [])
    ):
        raise ValueError("SQL source mismatch")
    return out


def citation_proof(response, evidence, corpus):
    """Join actual parent and specialist annotations to Search and approved revisions."""
    (message,) = [
        x
        for x in evidence["sql"]["messages"]
        if x["message_id"] == evidence["message"]
        and x["request_id"] == evidence["child"] + "-assistant"
    ]
    blocks = message["message_payload"]["content"]

    def citations(parts):
        return [
            a
            for x in parts
            if x["type"] == "text"
            for a in x.get("annotations", [])
            if a["type"] == "cortex_search_citation"
        ]

    annotations = citations(blocks)
    if not annotations or annotations != citations(response["answer"]["content"]):
        raise ValueError("missing or changed citations")
    hits = {}
    for block in blocks:
        result = block.get("tool_result", {})
        for part in result.get("content", []):
            blob = part.get("json")
            if not isinstance(blob, dict):
                continue
            for hit in blob.get("search_results", []):
                if (
                    result["status"] != "success"
                    or not hit["id"]
                    or hit["id"] in hits
                    or hit["search_service_name"] != result["name"]
                ):
                    raise ValueError("search attribution")
                hits[hit["id"]] = hit
    verified = []
    for item in annotations:
        hit = hits[item["search_result_id"]]
        if not hit["text"] or any(
            hit[k] != item[k] for k in ("doc_id", "doc_title", "text")
        ):
            raise ValueError("substituted citation")
        (doc,) = [x for x in corpus if x["doc"] == hit["doc_id"]]
        if not hit["search_service_name"].endswith("_" + doc["scope"]):
            raise ValueError("wrong service scope")
        title = hit["doc_title"].rsplit(" | ", 5)
        if (
            len(title) != 6
            or not title[0]
            or title[1:3] != ["document=" + doc["doc"], "revision=" + doc["revision"]]
            or title[4] != "sha256=" + doc["content_hash"]
            or not (
                re.fullmatch(
                    r"location=(?:(?:page|paragraph) [1-9]\d*|normalized lines [1-9]\d*-[1-9]\d*)",
                    title[3],
                )
                and re.fullmatch(r"chunk=[a-f0-9]{64}", title[5])
            )
        ):
            raise ValueError("unbound citation")
        verified.append(
            dict(
                doc=doc["doc"],
                revision=doc["revision"],
                chunk=title[5][6:],
                location=title[3][9:],
                content_hash=doc["content_hash"],
                hit=digest(hit),
            )
        )
    return verified


def route_proof(t, response, events, pins, *, thread=None, conversation=None):
    """Require unique parent and child spans and exact SQL, row and execution correspondence."""
    role = response["role"]
    master = response["name"]
    history = events["history"]["rows"]

    def query(qid):
        (row,) = [r for r in history if r["query_id"] == qid]
        if (
            row["role_name"] != role
            or row["warehouse_name"] != f"OILGAS_{t.env}_QUERY_WH"
            or row["execution_status"] != "SUCCESS"
            or not row["sql_sha"]
        ):
            raise PermissionError("query context")
        return row

    if conversation is None:
        query(response["query"])
    elif thread is None or response.get("query") or not conversation.get("chain"):
        raise ValueError("unbound REST conversation")
    if (
        pins[master] != response["version"]
        or response["answer"].get("status") != "completed"
    ):
        raise ValueError("root")
    (result,) = [
        x["tool_result"]
        for x in response["answer"]["content"]
        if x["type"] == "tool_result" and x["tool_result"]["type"] == "agent_router"
    ]
    if result["status"] != "success":
        raise ValueError("routing failed")
    (payload,) = [x["json"] for x in result["content"] if x["type"] == "json"]
    child = payload["subagent_name"].removeprefix(t.ai + ".")
    if child not in pins or payload["subagent_name"] != t.ai + "." + child:
        raise PermissionError("unexpected child")
    (span,) = [
        x
        for x in events[child]["rows"]
        if x["event"] == "Agent" and x["request_id"] == payload["request_id"]
    ]
    trace = span["trace_id"]

    def bound(name):
        rows = [x for x in events[name]["rows"] if x["trace_id"] == trace]
        (root,) = [x for x in rows if x["event"] == "Agent"]
        if (
            not trace
            or not root["request_id"]
            or root["version_name"] != pins[name]
            or root["principal_role"] != role
            or root["principal"] != role + "_SVC"
        ):
            raise PermissionError("unbound event")
        return root, rows

    root, _ = bound(master)
    if conversation is not None:
        chain = conversation["chain"]
        if (
            not conversation["reply"]
            or conversation["reply"] != chain[-1][0]
            or chain[-1][2] != "assistant"
            or chain[-2][2] != "user"
            or int(chain[-1][1]) != int(chain[-2][0])
            or int(chain[-2][1] or 0) != int(conversation["parent"])
            or conversation["origin"] != root["request_id"] + "-assistant"
            or conversation["request_id"]
            and conversation["request_id"] != root["request_id"]
            or conversation["output"] != response["answer"]["content"]
        ):
            raise ValueError("wrong parent or assistant")
    _, rows = bound(child)
    sql = [r for r in rows if r["event"] == "SqlExecution_SystemSQL"]
    verified = []
    ids = [s.get("query_id") for s in payload.get("sql_sources", [])]
    if not all(ids):
        raise ValueError("unidentified query")
    if sorted(ids) != sorted(x["sql_id"] for x in sql) or len(ids) != len(set(ids)):
        raise ValueError("missing SQL")
    if (
        any(x["name"] == "system_execute_sql" for x in payload.get("tool_uses", []))
        and not ids
    ):
        raise ValueError("no query evidence")
    persisted = thread_tables(payload, thread) if thread is not None else None
    for row in sql:
        q = query(row["sql_id"])
        tables = [
            x["table"]
            for x in payload.get("subagent_events", [])
            if x.get("table", {}).get("query_id") == q["query_id"]
        ]
        if persisted is None:
            (table,) = tables
        else:
            table = persisted[q["query_id"]]
            if sha256(table["sql"].encode()).hexdigest() != q["sql_sha"]:
                raise ValueError("SQL digest")
            if tables:
                (shown,) = tables
                # Router display tables render SQL NULL as an empty cell.
                # Compare in this direction only. Preserve typed NULLs for grading.
                rows = table["result_set"]["data"]
                display = [
                    ["" if cell is None else cell for cell in row] for row in rows
                ]
                if (
                    shown["result_set"].get(
                        "data",
                        []
                        if shown["result_set"]
                        .get("resultSetMetaData", {})
                        .get("numRows")
                        == 0
                        else None,
                    )
                    not in (rows, display)
                    or shown["tool_use_id"] != table["tool_use_id"]
                ):
                    raise ValueError("conflicting displayed table")
        data = table["result_set"]["data"]
        if (
            q.get("rows_written_to_result", q.get("rows_produced")) != row["nrows"]
            or len(data) != row["nrows"]
            or row["status"] != "200"
        ):
            raise ValueError("result mismatch")
        verified.append(
            dict(id=q["query_id"], sql=q["sql_sha"], data=digest(data), rows=len(data))
        )
    return dict(
        trace=trace,
        parent=root["request_id"],
        child=child,
        request=span["request_id"],
        role=role,
        version=pins[child],
        queries=verified,
        proof=[events[x]["query"] for x in (master, child, "history")]
        + ([thread["query"]] if thread is not None else []),
    )
