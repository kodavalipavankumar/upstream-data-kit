"""Two independent MCP paths. The synthetic provider requires an authenticated ingress."""

import json
import re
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


def connector(target, url):
    if (
        target.env != "DEV"
        or not re.fullmatch(
            r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}/mcp", url
        )
        or "snowflakecomputing.com" in url
    ):
        raise ValueError("separate HTTPS DEV endpoint required")
    obj = target.ai + ".TRAINING_MCP"
    integration = "OILGAS_TRAINING_DEV_" + target.release
    ddl = f"""CREATE API INTEGRATION {integration} API_PROVIDER=EXTERNAL_MCP
API_ALLOWED_PREFIXES=('{url}') API_USER_AUTHENTICATION=(TYPE=OAUTH_DYNAMIC_CLIENT OAUTH_RESOURCE_URL='{url}') ENABLED=TRUE;
CREATE EXTERNAL MCP SERVER {obj} WITH DISPLAY_NAME='DEV training' URL='{url}' API_INTEGRATION={integration};"""
    return ddl, {"mcp_servers": [{"server_spec": {"name": obj}}]}


def invoke(send, approved_digest, tool, arguments):
    def rpc(i, method, params):
        r = send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        if (
            r.get("id") != i
            or r.get("jsonrpc") != "2.0"
            or "error" in r
            or "result" not in r
        ):
            raise ValueError("invalid MCP result")
        return r["result"]

    listing = rpc(1, "tools/list", {})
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
    jsonschema.validate(arguments, spec["inputSchema"])
    result = rpc(2, "tools/call", {"name": tool, "arguments": arguments})
    if (
        result.get("isError")
        or not result.get("content")
        or not isinstance(result["content"], list)
        or any(
            not isinstance(x, dict)
            or x.get("type") != "text"
            or not isinstance(x.get("text"), str)
            or not x["text"].strip()
            for x in result["content"]
        )
        or len(json.dumps(result)) > 32768
    ):
        raise ValueError("incomplete or failed MCP call")
    if tool == "ask_oilgas":
        payload = json.loads(result["content"][0]["text"])
        if (
            payload.get("status") != "completed"
            or not payload.get("content")
            or payload.get("error")
        ):
            raise ValueError("incomplete managed agent run")
    return result["content"]


def ask_managed(client, approved_digest, question):
    target = client.target
    path = f"databases/{target.db}/schemas/AI_{target.release}/mcp-servers/OILGAS_MCP_{target.release}"
    return invoke(
        lambda req: client.post(path, req),
        approved_digest,
        "ask_oilgas",
        {"text": question},
    )
