"""Nonstreaming agent response validation. Returns sanitized evidence, never executes generated SQL."""

from dataclasses import dataclass
import json
import re
from ai.release.snapshot import digest


@dataclass(frozen=True)
class VerifiedQuery:
    query_id: str
    sql_hash: str
    rows_hash: str
    count: int
    role: str
    release: str
    request: str


def parse_agent(obj, *, target, role, request, allowed, verify_query):
    if isinstance(obj, str):
        if len(obj.encode()) > 2_000_000:
            raise ValueError("oversized")
        obj = json.loads(obj)
    if (
        not isinstance(obj, dict)
        or obj.get("warnings")
        or obj.get("error")
        or obj.get("error_code")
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
        if kind in {"text", "thinking", "chart", "table", "map"}:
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
            waiting[key] = len(tools)
            tools.append(
                dict(
                    name=name,
                    kind=allowed[name],
                    input_hash=digest(part["input"]),
                    queries=[],
                )
            )
            continue
        index = waiting.pop(key, None)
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
        if allowed[name] == "system_execute_sql" and not tools[index]["queries"]:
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
