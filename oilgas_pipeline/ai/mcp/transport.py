"""Bounded Streamable HTTP for the two read-only MCP experiments."""

import json
import re
import requests

from ai.mcp.contracts import connector, invoke, schema, TOOLS
from ai.release.snapshot import digest

PROTOCOL = "2025-06-18"


def response(payload, request_id):
    """Accept JSON or SSE notifications and exactly one matching final JSON-RPC response."""
    if len(payload) > 2_000_000:
        raise ValueError("oversize")
    raw = payload.decode("utf-8-sig").strip()
    if raw.startswith("{"):
        events = [json.loads(raw)]
    else:
        events = []
        for event in raw.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(
                line[5:].lstrip(" ")
                for line in event.splitlines()
                if line.startswith("data:")
            )
            if data and data != "[DONE]":
                events.append(json.loads(data))
    result = None
    for obj in events:
        if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0" or "error" in obj:
            raise ValueError("MCP response")
        if "id" not in obj and str(obj.get("method", "")).startswith("notifications/"):
            continue
        if (
            type(obj.get("id")) is not type(request_id)
            or obj.get("id") != request_id
            or result is not None
            or not isinstance(obj.get("result"), dict)
        ):
            raise ValueError("mismatched response")
        result = obj
    if result is None:
        raise ValueError("incomplete MCP response")
    return result


def external(target, url, access_token, tool, arguments, *, post=requests.post):
    """Use the dedicated remote token only at its configured OAuth resource."""
    connector(target, url)
    if tool not in TOOLS or not access_token or re.search(r"\s", access_token):
        raise PermissionError("remote scope")
    headers = {
        "Authorization": "Bearer " + access_token,
        "Accept": "application/json, text/event-stream",
    }

    def send(body):
        with post(
            url,
            json=body,
            headers=dict(headers),
            stream=True,
            allow_redirects=False,
            timeout=(5, 45),
        ) as res:
            if res.status_code in (401, 403):
                raise PermissionError("remote denied")
            if "id" not in body and res.status_code == 202:
                return
            if res.status_code != 200 or "id" not in body:
                raise ValueError("remote HTTP status")
            if body["method"] == "initialize":
                session = res.headers.get("Mcp-Session-Id")
                if session:
                    if not re.fullmatch("[!-~]+", session):
                        raise ValueError("session")
                    headers["Mcp-Session-Id"] = session
            return response(res.raw.read(2_000_001, decode_content=True), body["id"])

    result = send(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "oilgas-dev", "version": "1.0"},
            },
        }
    )["result"]
    if result["protocolVersion"] != PROTOCOL or "tools" not in result["capabilities"]:
        raise ValueError("protocol negotiation")
    headers["MCP-Protocol-Version"] = PROTOCOL
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    approved = digest([schema(n, v[0]) for n, v in TOOLS.items()])
    return invoke(send, approved, tool, arguments)


def introspection(endpoint, audience, client_id, secret, *, post=requests.post):
    """Validate opaque access tokens at the configured OAuth provider, outside the tool process."""
    from time import time
    from urllib.parse import urlsplit

    provider = urlsplit(endpoint)
    if (
        provider.scheme != "https"
        or not provider.hostname
        or provider.username
        or provider.fragment
        or not audience
        or not client_id
        or not secret
    ):
        raise ValueError("OAuth provider")

    def verify(token):
        if not token or any(c.isspace() for c in token):
            raise PermissionError("invalid token")
        try:
            with post(
                endpoint,
                data={"token": token},
                auth=(client_id, secret),
                allow_redirects=False,
                timeout=(5, 10),
                stream=True,
            ) as res:
                if res.status_code != 200:
                    raise PermissionError("token introspection")
                data = res.raw.read(65537, decode_content=True)
                if len(data) > 65536:
                    raise PermissionError("oversize")
                claims = json.loads(data)
                aud = claims["aud"]
                if (
                    claims["active"] is not True
                    or not claims["sub"]
                    or (
                        aud != audience
                        and not (isinstance(aud, list) and audience in aud)
                    )
                    or type(claims["exp"]) not in (int, float)
                    or not time() < claims["exp"]
                    or claims.get("nbf", 0) > time()
                    or not isinstance(claims["scope"], str)
                ):
                    raise PermissionError("invalid token claims")
                return set(claims["scope"].split())
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            raise PermissionError("unverified authorization") from exc

    return verify
