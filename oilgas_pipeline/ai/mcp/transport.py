"""Bounded Streamable HTTP for the two read-only MCP experiments."""

import json
import math
import os
import re
import requests
from ai.mcp.native import grants, inspect_integration, native, readback

__all__ = [
    "grants",
    "inspect_integration",
    "native",
    "readback",
    "introspection",
    "external",
    "response",
]

from ai.mcp.contracts import (
    connector,
    invoke,
    resource,
    schema,
    synthetic_result,
    validate_destination,
    TOOLS,
)
from ai.release.snapshot import digest

PROTOCOL = "2025-06-18"


def _object(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("ambiguous JSON object")
    return out


def _json(raw):
    def reject(_):
        raise ValueError("non-finite JSON number")

    return json.loads(raw, object_pairs_hook=_object, parse_constant=reject)


def _post(url, **kw):
    """No .netrc overrides, inherited proxies, redirects or reusable cookies."""
    from contextlib import contextmanager

    @contextmanager
    def request():
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.post(url, verify=True, **kw) as reply:
                    yield reply
        except requests.Timeout:
            raise TimeoutError("MCP transport timeout") from None
        except requests.RequestException:
            raise PermissionError("MCP transport failure") from None

    return request()


def response(payload, request_id):
    """Accept JSON or SSE notifications and exactly one matching final JSON-RPC response."""
    if len(payload) > 2_000_000:
        raise ValueError("oversize")
    raw = payload.decode("utf-8-sig").strip()
    if raw.startswith("{"):
        events = [_json(raw)]
    else:
        events = []
        for event in raw.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(
                line[5:].lstrip(" ")
                for line in event.splitlines()
                if line.startswith("data:")
            )
            if data and data != "[DONE]":
                events.append(_json(data))
    result = None
    for obj in events:
        if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0" or "error" in obj:
            raise ValueError("MCP response")
        if "id" not in obj and str(obj.get("method", "")).startswith("notifications/"):
            continue
        if (
            type(obj.get("id")) is not type(request_id)
            or obj.get("id") != request_id
            or set(obj) != {"jsonrpc", "id", "result"}
            or result is not None
            or not isinstance(obj.get("result"), dict)
        ):
            raise ValueError("mismatched response")
        result = obj
    if result is None:
        raise ValueError("incomplete MCP response")
    return result


def external(target, url, access_token, tool, arguments, *, post=None, hold=None):
    """Use the dedicated remote token only at its configured OAuth resource."""
    validate_destination(target, url)
    # A synthetic transport can only substitute an RFC 2606 example host.
    # The built-in authenticated transport always uses the pinned deployment.
    detached = post is not None and re.fullmatch(
        r"https://[a-z0-9-]+\.example\.org/mcp", url
    )
    if not detached:
        connector(target, url)
    if not isinstance(access_token, str) or not re.fullmatch(
        r"[A-Za-z0-9._~+/-]{1,8192}={0,2}", access_token
    ):
        raise PermissionError("remote scope")
    synthetic_result(tool, arguments)
    if detached:
        return _external(url, "detached", tool, arguments, post, None)
    from ops.allowance import request_lease

    with request_lease("mcp", hold=hold) as active:
        return _external(url, access_token, tool, arguments, post or _post, active)


def _external(url, access_token, tool, arguments, submit, hold):
    headers = {
        "Authorization": "Bearer " + access_token,
        "Accept": "application/json, text/event-stream",
    }

    def send(body):
        if hold is not None:
            hold.check()
        with submit(
            url,
            json=body,
            headers=dict(headers),
            stream=True,
            allow_redirects=False,
            timeout=(5, min(45, hold.remaining()) if hold is not None else 45),
        ) as res:
            if res.status_code in (401, 403):
                raise PermissionError("remote denied")
            if res.status_code in (429, 503):
                raise TimeoutError("remote rate or availability limit")
            if "id" not in body and res.status_code == 202:
                return
            if res.status_code != 200 or "id" not in body:
                raise ValueError("remote HTTP status")
            if hold is not None and res.headers.get("Content-Type", "").split(";")[
                0
            ].strip().lower() not in ("application/json", "text/event-stream"):
                raise ValueError("MCP media type")
            session = res.headers.get("Mcp-Session-Id")
            if body["method"] == "initialize":
                if session:
                    if not re.fullmatch("[!-~]{1,512}", session):
                        raise ValueError("session")
                    headers["Mcp-Session-Id"] = session
            elif session and headers.get("Mcp-Session-Id") != session:
                raise ValueError("session changed")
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
    if result != {
        "protocolVersion": PROTOCOL,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "oilgas-dev-training", "version": "1.0.0"},
    }:
        raise ValueError("protocol negotiation")
    headers["MCP-Protocol-Version"] = PROTOCOL
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    approved = digest([schema(n, v[0]) for n, v in TOOLS.items()])
    return invoke(send, approved, tool, arguments)


def introspection(endpoint, audience, client_id, secret, *, post=None):
    """Validate opaque access tokens at the configured OAuth provider, outside the tool process."""
    from time import time
    from urllib.parse import urlsplit

    provider = urlsplit(endpoint)
    if (
        provider.scheme != "https"
        or not provider.hostname
        or provider.username is not None
        or provider.password is not None
        or provider.query
        or provider.port is not None
        or not re.fullmatch(r"/[A-Za-z0-9/_-]+", provider.path)
        or provider.fragment
        or not audience
        or not client_id
        or not secret
    ):
        raise ValueError("OAuth provider")
    issuer = "https://" + provider.hostname
    detached = post is not None and provider.hostname.endswith(".example.org")
    if not detached:
        if (
            audience != resource()
            or endpoint != os.environ.get("OILGAS_MCP_INTROSPECTION")
            or issuer != os.environ.get("OILGAS_MCP_ISSUER")
            or not re.fullmatch(r"https://(?:[a-z0-9-]+\.)+[a-z]{2,}", issuer)
        ):
            raise PermissionError("unapproved OAuth authority")
    submit = post or _post

    def verify(token):
        if not token or any(c.isspace() for c in token):
            raise PermissionError("invalid token")
        try:
            with submit(
                endpoint,
                data={"token": "detached" if detached else token},
                auth=("detached", "detached") if detached else (client_id, secret),
                allow_redirects=False,
                timeout=(5, 10),
                stream=True,
            ) as res:
                if res.status_code != 200:
                    raise PermissionError("token introspection")
                data = res.raw.read(65537, decode_content=True)
                if len(data) > 65536:
                    raise PermissionError("oversize")
                claims = _json(data)
                aud = claims["aud"]
                if (
                    claims["active"] is not True
                    or not isinstance(claims["sub"], str)
                    or not claims["sub"].strip()
                    or claims.get("iss", issuer if detached else None) != issuer
                    or (
                        aud != audience
                        and not (isinstance(aud, list) and audience in aud)
                    )
                    or type(claims["exp"]) not in (int, float)
                    or not math.isfinite(claims["exp"])
                    or not time() < claims["exp"]
                    or type(claims.get("nbf", 0)) not in (int, float)
                    or not math.isfinite(claims.get("nbf", 0))
                    or claims.get("nbf", 0) > time()
                    or not isinstance(claims["scope"], str)
                    or claims["scope"].split() != ["dev:training:read"]
                ):
                    raise PermissionError("invalid token claims")
                return set(claims["scope"].split())
        except (
            requests.RequestException,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            TimeoutError,
        ):
            raise PermissionError("unverified authorization") from None

    return verify


if __name__ == "__main__":
    import argparse
    from ai.ci.semantic import Target
    from ai.mcp.native import deploy

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["deploy"])
    parser.add_argument("environment", choices=["DEV", "PROD"])
    parser.add_argument("release")
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    try:
        print(
            "external-readback",
            digest(
                deploy(Target(args.environment, args.release), attempt=args.attempt)
            ),
        )
    except Exception as error:
        raise SystemExit(
            "Native MCP deployment stopped (" + type(error).__name__ + ")"
        ) from None
