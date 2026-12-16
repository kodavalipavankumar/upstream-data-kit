"""Nonstreaming agent response validation. Returns sanitized evidence, never executes generated SQL."""

from dataclasses import dataclass
import json
import re
from ai.release.snapshot import digest


def telemetry(event, *, principal=None, key=None, role=None):
    """Project an opened private portal record, or one trace, without payloads.

    Supply an HMAC key when the principal has not already been pseudonymized.
    This projection is still restricted operational data. It never accepts a
    successful HTTP response as independent evidence of a correct answer.
    """
    import hmac
    import math

    trace = event.get("trace", event)
    if principal is None:
        principal = event["principal"]
    if key is not None:
        principal = hmac.digest(key, str(principal).encode(), "sha256").hex()
    if not re.fullmatch("[a-f0-9]{64}", principal):
        raise ValueError("pseudonymous principal required")

    def identifier(v):
        if v is None:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_.$:/-]{1,180}", str(v)):
            raise ValueError("invalid trace identifier")
        return str(v)

    def fields(source, names):
        return {k: identifier(source[k]) for k in names.split() if k in source}

    def count(n):
        if type(n) is not int or n < 0:
            raise ValueError("invalid execution count")
        return n

    request = identifier(
        trace.get("request") or trace.get("id") or trace.get("correlation")
    )
    elapsed = trace["elapsed_ms"]
    if (
        not request
        or type(elapsed) not in (float, int)
        or not math.isfinite(elapsed)
        or elapsed < 0
    ):
        raise ValueError("invalid execution observation")
    result = fields(
        trace,
        "trace_id correlation engine binding path release seal model harness "
        "status evidence receipt control serving environment agent version config "
        "decision semantic_view intent input_class output_class started_at",
    )
    result.update(
        request=request,
        principal=principal,
        role=identifier(role or event.get("role")),
        elapsed_ms=elapsed,
        executions=[],
        outcome="UNKNOWN",
    )
    for key in ("calls", "retries", "errors", "fanout"):
        if key in trace:
            result[key] = count(trace[key])
    receipts = (event.get("result") or {}).get("receipts", trace.get("receipts", {}))
    for row in receipts.values() if isinstance(receipts, dict) else receipts:
        execution = fields(
            row,
            "request request_id query parent_request_id thread_id message_id "
            "trace_id role environment release version model agent decision semantic_view",
        )
        execution["tools"] = []
        for tool in row.get("tools", []):
            if isinstance(tool, dict):
                item = fields(tool, "name status kind child request_id")
                item["queries"] = [identifier(q["id"]) for q in tool.get("queries", [])]
            else:
                name, status, error = tool
                item = dict(
                    name=identifier(name), status=identifier(status), error=bool(error)
                )
            execution["tools"].append(item)
        result["executions"].append(execution)
    return result


@dataclass(frozen=True)
class VerifiedQuery:
    query_id: str
    sql_hash: str
    rows_hash: str
    count: int
    role: str
    release: str
    request: str


def parse_agent(
    obj, *, target, role, request, allowed, verify_query, verify_child=None
):
    if isinstance(obj, str):
        if len(obj.encode()) > 2_000_000:
            raise ValueError("oversized")
        obj = json.loads(obj)
    if (
        not isinstance(obj, dict)
        or obj.get("warnings")
        or obj.get("error")
        or obj.get("error_code")
        or obj.get("status", "completed") != "completed"
    ):
        raise ValueError("incomplete run")
    content = obj.get("content")
    if not isinstance(content, list) or not content or not request or not role:
        raise ValueError("incomplete trace")
    tools = []
    seen = set()
    waiting = {}
    queries = set()
    for block in content:
        if not isinstance(block, dict):
            raise ValueError("block")
        kind = block.get("type")
        if kind in {"text", "thinking", "chart", "table", "map", "suggested_queries"}:
            continue
        if kind not in {"tool_use", "tool_result"} or not isinstance(
            block.get(kind), dict
        ):
            raise ValueError("unknown tool event")
        part = block[kind]
        key = part.get("tool_use_id")
        name = part.get("name")
        if (
            not isinstance(key, str)
            or not key
            or len(key) > 200
            or not isinstance(name, str)
            or name not in allowed
            or allowed[name] != part.get("type")
        ):
            raise PermissionError("unknown tool")
        if kind == "tool_use":
            if (
                key in seen
                or part.get("client_side_execute")
                or not isinstance(part.get("input"), dict)
            ):
                raise ValueError("invalid call")
            seen.add(key)
            waiting[key] = (len(tools), part["input"])
            tools.append(
                dict(
                    name=name,
                    kind=allowed[name],
                    input_hash=digest(part["input"]),
                    queries=[],
                )
            )
            continue
        index, inputs = waiting.pop(key, (None, None))
        if (
            index is None
            or tools[index]["name"] != name
            or part.get("status") != "success"
        ):
            raise ValueError("orphan or failed tool")
        parts = part.get("content")
        if not isinstance(parts, list) or not parts:
            raise ValueError("missing result")
        tools[index]["result_hash"] = digest(parts)
        if allowed[name] == "agent_router":
            child = inputs.get("subagent_name", "")
            if not re.fullmatch(re.escape(target.ai) + r"\.[A-Z0-9_]+_AGENT", child):
                raise PermissionError("foreign route")
            (payload,) = [p["json"] for p in parts if p.get("type") == "json"]
            if (
                payload.get("subagent_name") != child
                or not payload.get("request_id")
                or not verify_child
            ):
                raise ValueError("unverified routed call")
            proof = verify_child(child, payload["request_id"])
            if (
                not proof
                or proof["role"] != role
                or proof["request"] != payload["request_id"]
                or proof["release"] != target.release
                or proof["environment"] != target.env
                or not proof["tools"]
                or proof["agent"] != child
                or proof["version"] != proof["default"]
                or not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", proof["version"])
            ):
                raise PermissionError("child binding")
            reported = [x["query_id"] for x in payload.get("sql_sources", [])]
            verified = [q for x in proof["tools"] for q in x["queries"]]
            if sorted(reported) != sorted(q["id"] for q in verified) or len(
                set(reported)
            ) != len(reported):
                raise ValueError("child SQL disagreement")
            if any(x["kind"] == "agent_router" for x in proof["tools"]):
                raise ValueError("nested router")
            if (
                any(
                    x["name"] == "system_execute_sql"
                    for x in payload.get("tool_uses", [])
                )
                and not verified
            ):
                raise ValueError("child SQL absent")
            tools[index].update(
                child=child,
                version=proof["version"],
                queries=verified,
                child_trace=digest(proof),
            )
        for item in parts:
            if not isinstance(item, dict):
                raise ValueError("invalid result")
            if item.get("type") != "json":
                continue
            data = item.get("json")
            if not isinstance(data, dict):
                raise ValueError("invalid JSON payload")
            if not ({"query_id", "result_set", "sql"} & data.keys()):
                continue
            qid = data.get("query_id")
            if (
                not isinstance(qid, str)
                or not re.fullmatch(
                    "[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", qid
                )
                or qid in queries
            ):
                raise ValueError("missing or duplicate query")
            result = data.get("result_set")
            if (
                not isinstance(result, dict)
                or not isinstance(data.get("sql"), str)
                or not data["sql"].strip()
            ):
                raise ValueError("missing query content")
            meta = result.get("resultSetMetaData")
            rows = result.get("data")
            if (
                not isinstance(meta, dict)
                or type(meta.get("numRows")) is not int
                or not isinstance(rows, list)
                or meta["numRows"] != len(rows)
                or meta.get("partition", 0) != 0
                or any(not isinstance(row, list) for row in rows)
            ):
                raise ValueError("truncated result")
            expected = VerifiedQuery(
                qid,
                digest(data["sql"]),
                digest(rows),
                len(rows),
                role,
                target.release,
                request,
            )
            if verify_query(qid) != expected:
                raise PermissionError("independent evidence mismatch")
            queries.add(qid)
            tools[index]["queries"].append(
                dict(
                    id=qid,
                    rows=expected.count,
                    sql=expected.sql_hash,
                    data=expected.rows_hash,
                )
            )
        if (
            allowed[name] in {"system_execute_sql", "cortex_analyst_text_to_sql"}
            and not tools[index]["queries"]
        ):
            raise ValueError("query proof absent")
    if waiting or not tools:
        raise ValueError("incomplete calls")
    return dict(
        request=request,
        release=target.release,
        environment=target.env,
        role=role,
        tools=tools,
    )
