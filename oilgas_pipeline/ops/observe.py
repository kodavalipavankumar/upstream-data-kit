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
        if not re.fullmatch(r"[A-Za-z0-9_.$:/+-]{1,180}", str(v)):
            raise ValueError("invalid trace identifier")
        return str(v)

    def fields(source, names):
        return {
            k: identifier(str(source[k]).replace(" ", "T"))
            if k in ("started_at", "finished_at") and source[k]
            else identifier(source[k])
            for k in names.split()
            if k in source
        }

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
        "decision semantic_view intent input_class output_class started_at finished_at account",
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
    for key in ("sql_result_cache", "application_cache", "discovery_cache"):
        if key in trace:
            if trace[key] not in ("hit", "miss", "disabled", None):
                raise ValueError("unknown cache classification")
            result[key] = trace[key]
    if trace.get("input"):
        if not re.fullmatch("[0-9a-f]{64}", trace["input"]):
            raise ValueError("unhashed input")
        result["input_digest"] = trace["input"]
    receipts = (event.get("result") or {}).get("receipts", trace.get("receipts", {}))
    result["auxiliary"] = [identifier(q) for q in trace.get("authorization", [])]
    for short, label in (("started", "started_at"), ("completed", "finished_at")):
        if short in trace:
            result[label] = identifier(trace[short])

    def project(row, *, shared=None):
        original = row
        if shared is not None:
            row = {
                **{
                    k: shared[k]
                    for k in (
                        "account",
                        "environment",
                        "query_tag",
                        "principal",
                        "release",
                        "role",
                        "request",
                    )
                    if k in shared
                },
                **row,
            }
        execution = fields(
            row,
            "request request_id query parent_request_id thread_id message_id "
            "trace_id role environment release version model agent decision semantic_view "
            "type provider_request provider_parent thread message resource reference "
            "account started_at finished_at status",
        )
        # The local request ID tracks the app execution. It is never a
        # substitute for the Snowflake request ID, including when unavailable.
        if "provider_request" in row:
            execution["request_id"] = identifier(row["provider_request"])
        if "provider_parent" in row:
            execution["parent_request_id"] = identifier(row["provider_parent"])
        for short in ("thread", "message"):
            if short in execution:
                execution[short + "_id"] = execution[short]
        if "principal" in row:
            if not re.fullmatch("[a-f0-9]{64}", row["principal"]):
                raise ValueError("unredacted service identity")
            execution["service_principal"] = row["principal"]
        tag = row.get("query_tag") or trace.get("query_tag")
        if tag:
            from hashlib import sha256

            if trace.get("query_tag") and trace["query_tag"] != tag:
                raise ValueError("wrong session tag")
            execution["tag_hash"] = sha256(tag.encode()).hexdigest()
        execution["statements"] = [
            fields(q, "query sql history result_scan rows view")
            for q in row.get("queries", [])
        ]
        execution["tools"] = []
        for tool in row.get("tools", []):
            if isinstance(tool, dict):
                item = fields(tool, "id name status kind child request_id native_name")
                item["queries"] = [
                    identifier(q.get("id") or q.get("query"))
                    if isinstance(q, dict)
                    else identifier(q)
                    for q in tool.get("queries", [])
                ]
                if not item["queries"] and item.get("name") == "system_execute_sql":
                    item["queries"] = [q["query"] for q in execution["statements"]]
            else:
                name, status, error = tool
                item = dict(
                    name=identifier(name), status=identifier(status), error=bool(error)
                )
            execution["tools"].append(item)
        execution["receipt_digest"] = digest(original)
        result["executions"].append(execution)

    for row in receipts.values() if isinstance(receipts, dict) else receipts:
        if not row.get("submitted") and not row.get("query"):
            if row.get("status") in {"BLOCKED", "AMBIGUOUS", "NO_DATA"} and not row.get(
                "tools"
            ):
                continue
        result["auxiliary"].extend(
            identifier(q)
            for name in ("source_queries", "originals")
            for q in row.get(name, [])
        )
        result["auxiliary"].extend(
            identifier(row[k])
            for k in ("reference", "readback", "server_query")
            if row.get(k)
        )
        result["auxiliary"].extend(
            identifier(q[k])
            for q in row.get("queries", [])
            for k in ("history", "result_scan")
            if q.get(k)
        )
        if row.get("router"):
            if row["router"].get("thread_query"):
                result["auxiliary"].append(identifier(row["router"]["thread_query"]))
            project(row["router"], shared=row)
        project(row)
    result["link"] = digest([event.get("trace"), receipts])
    agents = sorted({r["agent"] for r in result["executions"] if r.get("agent")})
    if agents:
        result.setdefault("agent", "+".join(agents))
    if "intent" not in result and trace.get("path"):
        result["intent"] = identifier(trace["path"])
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
    tools: list[dict] = []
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
            or inputs is None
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
