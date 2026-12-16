"""Explicit OAuth transport. No inherited administrator connection or automatic SQL execution."""

import json
import os
import re
from urllib.parse import quote
import requests


def messages(question):
    if not question.strip() or len(question.encode()) > 6000:
        raise ValueError("question")
    return [{"role": "user", "content": [{"type": "text", "text": question}]}]


class Snowflake:
    def __init__(self, host, token, target):
        if not re.fullmatch(r"[a-z0-9.-]+\.snowflakecomputing\.com", host) or not token:
            raise ValueError("Snowflake host and scoped token required")
        self.base = "https://" + host + "/api/v2/"
        self.target = target
        self._token = token

    def post(self, path, body, *, hold=None):
        from ops.allowance import request_lease

        target = self.target
        host = (
            os.environ.get("SNOWFLAKE_HOST")
            or os.environ.get("SNOWFLAKE_ACCOUNT", "").lower()
            + ".snowflakecomputing.com"
        )
        if target.env != "DEV" or self.base != "https://" + host + "/api/v2/":
            raise PermissionError("direct transport requires configured DEV account")
        root = f"databases/{target.db}/schemas/AI_{target.release}/"
        if path == "cortex/analyst/message":
            view = body.get("semantic_view", "")
            if not re.fullmatch(re.escape(target.ai) + r"\.[A-Z0-9_]+_SV", view):
                raise PermissionError("foreign view")
            feature = "analyst"
        elif path == root + "mcp-servers/OILGAS_MCP_" + target.release:
            feature = "agent"
        elif re.fullmatch(
            re.escape(root)
            + r"agents/[A-Z0-9_]+/versions/VERSION%24(?:[2-9]|[1-9][0-9]+):run",
            path,
        ):
            feature = "agent"
        else:
            raise PermissionError("unsupported endpoint")
        with request_lease(feature, hold=hold) as lease:
            lease.check()
            return self._send(path, body)

    def _send(self, path, body):
        headers = {
            "Authorization": "Bearer " + self._token,
            "X-Snowflake-Authorization-Token-Type": "OAUTH",
        }
        if "/mcp-servers/" in path:
            headers["Accept"] = "application/json, text/event-stream"
        with requests.post(
            self.base + path,
            json=body,
            headers=headers,
            timeout=(5, 45),
            stream=True,
            allow_redirects=False,
        ) as res:
            if res.status_code in (401, 403):
                raise PermissionError("denied")
            if res.status_code in (429, 503):
                raise TimeoutError("transient")
            if res.status_code != 200:
                raise ValueError(f"HTTP {res.status_code}")
            payload = res.raw.read(2000001, decode_content=True)
            if len(payload) > 2000000:
                raise ValueError("oversize")
            if "/mcp-servers/" in path:
                from ai.mcp.transport import response

                obj = response(payload, body["id"])
            else:
                obj = json.loads(payload)
            if not isinstance(obj, dict) or obj.get("error"):
                raise ValueError("failed response")
            return obj

    def agent(self, fqn, version, question, thread=None):
        if not fqn.startswith(self.target.ai + ".") or not re.fullmatch(
            "[A-Z0-9_]+", fqn[len(self.target.ai) + 1 :]
        ):
            raise PermissionError("foreign agent")
        if not re.fullmatch(r"VERSION\$[1-9]\d*", version) or version == "VERSION$1":
            raise ValueError("pin later version")
        db, schema, name = fqn.split(".")
        body = {"messages": messages(question), "stream": False}
        if thread:
            body.update(thread_id=thread.id, parent_message_id=thread.parent)
        path = f"databases/{db}/schemas/{schema}/agents/{name}/versions/{quote(version)}:run"
        result = self.post(path, body)
        if (
            not result.get("content")
            or result.get("error_code")
            or result.get("status", "completed") != "completed"
        ):
            raise ValueError("incomplete agent result")
        return result

    def analyst(self, view, question):
        if not re.fullmatch(re.escape(self.target.ai) + r"\.[A-Z0-9_]+_SV", view):
            raise PermissionError("foreign view")
        return self.post(
            "cortex/analyst/message",
            {"messages": messages(question), "semantic_view": view, "stream": False},
        )
