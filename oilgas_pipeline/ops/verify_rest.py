"""Short-lived keypair JWT for verified personal trial read APIs."""

from base64 import b64encode, urlsafe_b64encode
from hashlib import sha256
import os
import json
import time
import requests
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import serialization as ser, hashes
from ai.release.snapshot import canonical
from ops.session import OUT


def evaluate(r, der, t, budget, attempt, *, analyst=True):
    if t.env != "DEV" or r.role != "OILGAS_DEV_VALIDATOR" or not attempt.isidentifier():
        raise PermissionError("read-only DEV session")
    host = r.con.host
    if not host.lower().endswith(".snowflakecomputing.com"):
        raise PermissionError("account URL")
    key = ser.load_der_private_key(der, None)
    public = key.public_key().public_bytes(
        ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
    )
    subject = os.environ["SNOWFLAKE_ACCOUNT"].upper() + "." + r.role + "_SVC"
    issuer = subject + ".SHA256:" + b64encode(sha256(public).digest()).decode()
    now = int(time.time())

    def enc(x):
        return urlsafe_b64encode(x).rstrip(b"=")

    data = (
        enc(canonical(dict(alg="RS256", typ="JWT")))
        + b"."
        + enc(canonical(dict(iss=issuer, sub=subject, iat=now, exp=now + 240)))
    )
    token = (
        data + b"." + enc(key.sign(data, padding.PKCS1v15(), hashes.SHA256()))
    ).decode()

    def post(path, body, op):
        response = requests.post(
            "https://" + host + "/api/v2/" + path,
            json=body,
            headers={
                "Authorization": "Bearer " + token,
                "X-Snowflake-Authorization-Token-Type": "KEYPAIR_JWT",
                "Accept": "application/json, text/event-stream",
            },
            allow_redirects=False,
            timeout=70,
        )
        if response.status_code == 200 and response.headers.get(
            "Content-Type", ""
        ).startswith("text/event-stream"):
            events = []
            for line in response.content.decode("utf8").splitlines():
                if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                    events.append(json.loads(line[5:].strip()))
            replies = [
                x
                for x in events
                if x.get("id") == body["id"] and ("result" in x or "error" in x)
            ]
            if len(replies) != 1:
                raise ValueError("incomplete MCP stream")
            obj = replies[0]
            (OUT / (attempt + op + ".json")).write_bytes(canonical(obj))
            return obj
        try:
            obj = response.json()
        except ValueError:
            print(op, response.status_code, response.headers.get("Content-Type"))
            return {}
        print(
            op,
            response.status_code,
            obj.get("code"),
            obj.get("request_id"),
            list(obj.get("result", {})),
            flush=True,
        )
        if response.ok:
            (OUT / (attempt + op + ".json")).write_bytes(canonical(obj))
            return obj
        return {}

    path = f"databases/{t.db}/schemas/AI_{t.release}/mcp-servers/OILGAS_MCP_{t.release}"
    listing = post(
        path, {"id": 1, "jsonrpc": "2.0", "method": "tools/list", "params": {}}, "list"
    )
    tools = listing.get("result", {}).get("tools", [])
    print(
        "MCP",
        [
            (x["name"], list(x.get("inputSchema", {}).get("properties", {})))
            for x in tools
        ],
    )
    result = r.sql(
        f"call {t.ai}.resolve_approved_term('water cut','production')"
    ).fetchone()[0]
    (row,) = json.loads(result)["rows"]
    if (row["TERM_ID"], row["FIELD"], row["LOGICAL_RESOURCE_ID"]) != (
        "water_cut",
        "period_water_cut",
        "SV01",
    ):
        raise ValueError("unapproved binding")
    question = "Calculate Volve water cut by wellbore for 2015."
    for slot, prompt in [
        ("base", question),
        (
            "context",
            question
            + " Reviewed term water_cut, revision 1. Use SV01 period_water_cut, the produced water fraction of produced liquid for the selected period. Return a fraction.",
        ),
    ]:
        if not analyst:
            break
        budget.reserve(attempt + slot, "inference", 42)
        payload = {
            "semantic_view": t.ai + ".VOLVE_PRODUCTION_MONTHLY_SV",
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": prompt}]}
            ],
        }
        answer = post("cortex/analyst/message", payload, slot)
        print(
            slot, [x.get("type") for x in answer.get("message", {}).get("content", [])]
        )
        if not answer:
            break
    names = {x["name"] for x in tools}
    if len(names) != len(tools) or names - {
        "ask_oilgas",
        "ASYNC_AGENT_RUN_STATUS",
        "AGENT_RUN_RESULT",
        "ASYNC_AGENT_RUN_CANCEL",
    }:
        raise ValueError("unrecognized MCP capability")
    if (
        "ask_oilgas" in names
        and "text"
        in next(x for x in tools if x["name"] == "ask_oilgas")["inputSchema"][
            "properties"
        ]
    ):
        budget.reserve(attempt + "mcp", "inference", 190)
        result = post(
            path,
            {
                "id": 2,
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "ask_oilgas",
                    "arguments": {"text": "How much oil did Volve produce in 2015?"},
                },
            },
            "call",
        )
        print(
            "read call",
            result.get("result", {}).get("isError"),
            len(result.get("result", {}).get("content", [])),
        )
