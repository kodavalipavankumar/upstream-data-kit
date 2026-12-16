"""Two independent MCP paths. The synthetic provider requires an authenticated ingress."""

import json
import os
from pathlib import Path
import re
import tomllib
import yaml
from ai.release.snapshot import digest

TOOLS = {
    "lookup_glossary": ("term", {"TVD": "True vertical depth", "MD": "Measured depth"}),
    "get_reference": (
        "doc_id",
        {"depth-v1": "Measured depth follows the path. Check datum and units."},
    ),
}


def schema(name, key):
    return {
        "name": name,
        "description": "Read synthetic training content by exact " + key,
        "inputSchema": {
            "type": "object",
            "properties": {key: {"type": "string", "maxLength": 64}},
            "required": [key],
            "additionalProperties": False,
        },
    }


def remote(request, scopes):
    if (
        not isinstance(scopes, (set, frozenset, list, tuple))
        or "dev:training:read" not in scopes
    ):
        raise PermissionError("scope")
    result = {"jsonrpc": "2.0", "id": request.get("id")}
    method = request.get("method")
    params = request.get("params", {})
    if request.get("jsonrpc") != "2.0" or not isinstance(params, dict):
        return dict(result, error={"code": -32600, "message": "Invalid request"})
    if method == "initialize":
        value = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "oilgas-dev-training", "version": "1.0.0"},
        }
    elif method == "notifications/initialized":
        return None
    elif method == "ping":
        value = {}
    elif method == "tools/list":
        value = {"tools": [schema(n, x[0]) for n, x in TOOLS.items()]}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments")
        if not isinstance(name, str) or name not in TOOLS:
            return dict(result, error={"code": -32602, "message": "Unknown tool"})
        key, values = TOOLS[name]
        if (
            not isinstance(args, dict)
            or set(args) != {key}
            or not isinstance(args[key], str)
            or not re.fullmatch(r"[A-Za-z0-9 -]{1,64}", args[key])
        ):
            return dict(result, error={"code": -32602, "message": "Invalid arguments"})
        item = values.get(args[key])
        value = {
            "content": [{"type": "text", "text": item or "No reference"}],
            "isError": item is None,
        }
    else:
        return dict(result, error={"code": -32601, "message": "Method unavailable"})
    return dict(result, result=value)


def application(verify):
    """WSGI POST endpoint behind approved TLS/OAuth. verify validates bearer, audience and expiry."""

    def handle(env, start):
        def respond(status, data=b""):
            start(
                status,
                [("Content-Type", "application/json"), ("Cache-Control", "no-store")],
            )
            return [data]

        if env.get("REQUEST_METHOD") != "POST" or env.get("PATH_INFO") != "/mcp":
            return respond("405 Method Not Allowed")
        try:
            auth = env.get("HTTP_AUTHORIZATION", "")
            if not auth.startswith("Bearer "):
                raise PermissionError()
            scopes = verify(auth[7:])
            size = int(env.get("CONTENT_LENGTH", "0"))
            if not 0 < size < 16384:
                return respond("413 Payload Too Large")
            request = json.loads(env["wsgi.input"].read(size))
            if not isinstance(request, dict):
                raise ValueError()
            result = remote(request, scopes)
            return (
                respond("202 Accepted")
                if result is None
                else respond("200 OK", json.dumps(result).encode())
            )
        except PermissionError:
            return respond("403 Forbidden")
        except (TypeError, ValueError):
            return respond("400 Bad Request")

    return handle


def managed(target):
    name = target.ai + ".OILGAS_MCP_" + target.release
    spec = {
        "tools": [
            {
                "name": "ask_oilgas",
                "type": "CORTEX_AGENT_RUN",
                "identifier": target.ai + ".MASTER_ORCHESTRATOR",
                "description": "Query governed oil and gas specialists",
                "title": "Oil and gas",
            }
        ]
    }
    return (
        f"CREATE MCP SERVER {name} FROM SPECIFICATION $$\n"
        + yaml.safe_dump(spec)
        + "$$;"
    )


def resource():
    """Trust deployment configuration only, never a destination from tool input."""
    origin = os.environ.get("OILGAS_MCP_ORIGIN")
    config = Path(__file__).resolve().parents[2] / "mcp_worker" / "wrangler.local.toml"
    if config.is_file():
        local = tomllib.loads(config.read_text(encoding="utf-8-sig"))["vars"]["ISSUER"]
        if origin and origin != local:
            raise PermissionError("deployment origin mismatch")
        origin = local
    if not re.fullmatch(
        r"https://oilgas-training-mcp\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev",
        origin or "",
    ):
        raise PermissionError("missing approved training deployment")
    return origin + "/mcp"


def validate_destination(target, url):
    if (
        target.env != "DEV"
        or not re.fullmatch(
            r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}/mcp", url
        )
        or "snowflakecomputing.com" in url
    ):
        raise ValueError("separate HTTPS DEV endpoint required")


def connector(target, url):
    validate_destination(target, url)
    if url != resource():
        raise PermissionError("unapproved connector destination")
    obj = target.ai + ".TRAINING_MCP"
    integration = "OILGAS_TRAINING_DEV_" + target.release
    ddl = f"""CREATE API INTEGRATION {integration} API_PROVIDER=EXTERNAL_MCP
API_ALLOWED_PREFIXES=('{url}') API_USER_AUTHENTICATION=(TYPE=OAUTH_DYNAMIC_CLIENT OAUTH_RESOURCE_URL='{url}') ENABLED=TRUE;
CREATE EXTERNAL MCP SERVER {obj} WITH DISPLAY_NAME='DEV training' URL='{url}' API_INTEGRATION={integration};"""
    return ddl, {"mcp_servers": [{"server_spec": {"name": obj}}]}


def synthetic_result(tool, arguments):
    """Reject non-synthetic inputs before dispatch, even if they satisfy JSON Schema."""
    if tool not in TOOLS or type(arguments) is not dict:
        raise PermissionError("unapproved synthetic request")
    key, entries = TOOLS[tool]
    if (
        set(arguments) != {key}
        or type(arguments[key]) is not str
        or arguments[key] not in entries
    ):
        raise PermissionError("unapproved synthetic argument")
    return {
        "isError": False,
        "content": [{"type": "text", "text": entries[arguments[key]]}],
    }


def invoke(send, approved_digest, tool, arguments):
    def rpc(i, method, params):
        r = send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        if (
            not isinstance(r, dict)
            or type(r.get("id")) is not int
            or r.get("id") != i
            or r.get("jsonrpc") != "2.0"
            or set(r) != {"id", "jsonrpc", "result"}
            or not isinstance(r.get("result"), dict)
        ):
            raise ValueError("invalid MCP result")
        return r["result"]

    listing = rpc(1, "tools/list", {})
    if not isinstance(listing.get("tools"), list) or not all(
        isinstance(t, dict) and isinstance(t.get("name"), str) for t in listing["tools"]
    ):
        raise ValueError("invalid MCP discovery")
    names = [tool["name"] for tool in listing["tools"]]
    if (
        len(names) != len(set(names))
        or listing.get("nextCursor")
        or digest(listing["tools"]) != approved_digest
    ):
        raise ValueError("capability drift")
    if tool not in set(TOOLS) | {"ask_oilgas"} or tool not in [
        t["name"] for t in listing["tools"]
    ]:
        raise PermissionError(tool)
    import jsonschema

    spec = next(t for t in listing["tools"] if t["name"] == tool)
    if tool in TOOLS and listing != {
        "tools": [schema(n, v[0]) for n, v in TOOLS.items()]
    }:
        raise ValueError("unreviewed external tool schema")
    expected = synthetic_result(tool, arguments) if tool in TOOLS else None
    jsonschema.validate(arguments, spec["inputSchema"])
    result = rpc(2, "tools/call", {"name": tool, "arguments": arguments})
    if (
        result.get("isError", False) is not False
        or set(result)
        - (
            {"content", "isError", "structuredContent"}
            if tool == "ask_oilgas"
            else {"content", "isError"}
        )
        or not result.get("content")
        or not isinstance(result["content"], list)
        or len(result["content"]) != 1
        or any(
            not isinstance(x, dict)
            or set(x) != {"type", "text"}
            or x.get("type") != "text"
            or not isinstance(x.get("text"), str)
            or not x["text"].strip()
            for x in result["content"]
        )
        or len(json.dumps(result)) > 32768
    ):
        raise ValueError("incomplete or failed MCP call")
    if expected is not None and expected != result:
        raise ValueError("unexpected synthetic MCP result")
    if tool == "ask_oilgas":
        from ai.control_plane.trust import decode

        payload = decode(result["content"][0]["text"])
        if "structuredContent" in result and digest(
            result["structuredContent"]
        ) != digest(payload):
            raise ValueError("conflicting managed MCP payloads")
        if (
            not isinstance(payload, dict)
            or payload.get("status") != "completed"
            or not isinstance(payload.get("content"), list)
            or not payload.get("content")
            or any(
                not isinstance(part, dict)
                or part.get("type")
                not in {
                    "text",
                    "thinking",
                    "tool_use",
                    "tool_result",
                    "chart",
                    "table",
                    "map",
                    "suggested_queries",
                }
                for part in payload["content"]
            )
            or payload.get("error")
            or payload.get("warnings")
            or payload.get("error_code")
        ):
            raise ValueError("incomplete managed agent run")
    return result["content"]


def ask_managed(client, approved_digest, question, *, hold=None):
    from ai.client import Snowflake, messages
    from ops.allowance import request_lease
    from contextlib import nullcontext

    messages(question)
    target = client.target
    path = f"databases/{target.db}/schemas/AI_{target.release}/mcp-servers/OILGAS_MCP_{target.release}"
    if isinstance(client, Snowflake):
        host = (
            os.environ.get("SNOWFLAKE_HOST")
            or os.environ.get("SNOWFLAKE_ACCOUNT", "").lower()
            + ".snowflakecomputing.com"
        )
        if client.base != "https://" + host + "/api/v2/":
            raise PermissionError("unapproved managed MCP account")
        scope = request_lease("agent", hold=hold)
    else:
        # Detached protocol adapters do not own the authenticated HTTP sender.
        scope = nullcontext()
    with scope as active:

        def send(req):
            if active is not None:
                active.check()
                return client.post(path, req, hold=active)
            return client.post(path, req)

        return invoke(send, approved_digest, "ask_oilgas", {"text": question})
