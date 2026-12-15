"""Verify nested router output with role-scoped Snowflake monitoring and query history."""

import re

from ai.release.snapshot import digest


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


def route_proof(t, response, events, pins):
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

    query(response["query"])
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
    _, rows = bound(child)
    sql = [r for r in rows if r["event"] == "SqlExecution_SystemSQL"]
    verified = []
    ids = [s["query_id"] for s in payload.get("sql_sources", [])]
    if sorted(ids) != sorted(x["sql_id"] for x in sql) or len(ids) != len(set(ids)):
        raise ValueError("missing SQL")
    if (
        any(x["name"] == "system_execute_sql" for x in payload.get("tool_uses", []))
        and not ids
    ):
        raise ValueError("no query evidence")
    for row in sql:
        q = query(row["sql_id"])
        (table,) = [
            x["table"]
            for x in payload.get("subagent_events", [])
            if x.get("table", {}).get("query_id") == q["query_id"]
        ]
        data = table["result_set"]["data"]
        if (
            q["rows_produced"] != row["nrows"]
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
        proof=[events[x]["query"] for x in (master, child, "history")],
    )
