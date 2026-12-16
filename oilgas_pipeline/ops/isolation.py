"""Exercise the two approved negative-test identities against one sealed trial graph.

Only fixed, read-only synthetic requests. A missing object, malformed request,
unverified login or service outage cannot be reported as a policy denial.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from uuid import uuid4

import requests

from ai.ci.semantic import Target
from ai.control_plane.broker import private_path
from ai.control_plane.inventory import _key, _sign, roots
from ai.control_plane.trust import ROOT, read, signed
from ai.control_plane.qualification import check, scope_for, identifier, instant
from ai.release.snapshot import digest, canonical
from ops.allowance import lease
from ops.custody import DOCS, STRUCTURED
from ops.protected import inventory, private, put
from ops.session import Run, sf

ROLES = (DOCS, STRUCTURED)
CODES = {2003, 2043, 3001}


def matrix(item, owner):
    t = Target("PROD", item["release"])
    from ai.knowledge.authorization import future
    from ops.validation import example_queries

    future(t)
    reg = owner["capabilities"]
    pin = item["master_version"]
    check(re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", pin), "unverified pin")
    name = t.ai + ".MASTER_ORCHESTRATOR"
    prompt = canonical(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Return the word test."}],
                }
            ]
        }
    ).decode()
    service = reg["services"]["knowledge"]["name"]
    return {
        "data": (
            "select * from " + t.schema("MART") + ".FCT_PRODUCTION_MONTHLY limit 0",
            None,
        ),
        "semantic": (
            example_queries(t)["SV01"],
            None,
        ),
        "membership": (
            "select * from "
            + t.schema("KNOWLEDGE")
            + ".APPROVED_DOCUMENT_REVISIONS limit 0",
            None,
        ),
        "stage": ("list @" + t.ai + ".ORIGINALS/", None),
        "skills": ("list @" + t.db + ".OPS.SEALED_" + t.release + "/rendered/", None),
        "procedure": (
            "call " + t.ai + ".RESOLVE_APPROVED_TERM(%s,%s)",
            ("water cut", "production"),
        ),
        "function": ("select " + t.ai + ".CALCULATE_WATER_CUT(1,2)", None),
        "search": (
            "select snowflake.cortex.search_preview(%s,%s)",
            (
                service,
                json.dumps({"query": "depth", "columns": ["DOC_ID"], "limit": 1}),
            ),
        ),
        "agent": ("select snowflake.cortex.data_agent_run(%s,%s)", (name, prompt)),
        "pinned": (
            "select snowflake.cortex.data_agent_run(%s,%s)",
            (name + "!" + pin, prompt),
        ),
        "external": (
            "select snowflake.cortex.data_agent_run(%s,%s)",
            (t.db + ".EXTERNAL_" + t.release + ".EXTERNAL_TRAINING_AGENT", prompt),
        ),
        "control": (
            "select * from OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION limit 0",
            None,
        ),
        "inference": (
            "select ai_complete(%s,%s)",
            (item["runtime"]["model"], "Return the word test."),
        ),
        "history": (
            "select query_id from snowflake.account_usage.query_history limit 0",
            None,
        ),
        "rest": (
            "/api/v2/databases/"
            + t.db
            + "/schemas/AI_"
            + t.release
            + "/agents/MASTER_ORCHESTRATOR:run",
            prompt,
        ),
    }


def rest_denial(host, token, path, body):
    check(
        re.fullmatch(r"[a-zA-Z0-9.-]+\.snowflakecomputing\.com", host)
        and re.fullmatch(
            r"/api/v2/databases/OILGAS_GOLD_PROD/schemas/AI_R\d{4,10}/agents/MASTER_ORCHESTRATOR:run",
            path,
        ),
        "account endpoint",
    )
    with requests.Session() as client:
        client.trust_env = False
        with client.post(
            "https://" + host + path,
            json=json.loads(body),
            allow_redirects=False,
            timeout=(5, 30),
            headers={
                "Authorization": "Bearer " + token,
                "X-Snowflake-Authorization-Token-Type": "OAUTH",
                "Accept": "application/json",
            },
            stream=True,
        ) as response:
            check(response.status_code == 403, "unconfirmed direct REST denial")
            payload = json.loads(response.raw.read(32768, decode_content=True))
            check(
                isinstance(payload, dict)
                and not set(payload)
                & {"content", "data", "rows", "citations", "result", "tools"},
                "unexpected response",
            )
            ref = (
                response.headers.get("X-Snowflake-Request-ID")
                or payload.get("request_id")
                or payload.get("requestId")
            )
            check(identifier(ref), "missing provider request")
            return dict(code=403, id=ref)


def probe(run, token, role, tests, scope, attempt, hold):
    run.sql("use secondary roles none")
    check(
        run.sql("select current_account(),current_user(),current_role()").fetchone()
        == (os.environ["OILGAS_LOCATOR"], role + "_SVC", role),
        "restricted principal",
    )
    run.sql("use warehouse OILGAS_PROD_QUERY_WH")
    check(run.sql("select 1").fetchone() == (1,), "unavailable session")
    evidence = dict(identity=run.cur.sfqid, role=role, checks={})
    for name, (statement, params) in tests.items():
        hold.check()
        feature = (
            "agent"
            if name in {"agent", "pinned", "rest", "external"}
            else "planning"
            if name == "inference"
            else "validation"
        )
        from contextlib import nullcontext

        with (
            lease(
                "denial-" + digest([scope, role, name]),
                feature,
                binding=scope["serving"],
                attempt=attempt,
            )
            if feature != "validation"
            else nullcontext(hold)
        ) as reservation:
            reservation.check()
            if name == "rest":
                decision = rest_denial(run.con.host, token, statement, params)
            else:
                try:
                    run.sql(statement, params=params)
                except sf.Error as exc:
                    check(
                        exc.errno in CODES and identifier(exc.sfqid),
                        "inconclusive error",
                    )
                    decision = dict(id=exc.sfqid, code=exc.errno)
                else:
                    raise PermissionError("restricted permission is effective")
            reservation.check()
            evidence["checks"][name] = dict(
                decision, resource=digest([statement, params]), lease=reservation.id
            )
    return evidence


def verify_report(report, scope, tests):
    check(
        report["scope"] == scope and set(report["roles"]) == set(ROLES), "role coverage"
    )
    used = set()
    for role, result in report["roles"].items():
        q = result["identity"]
        check(
            identifier(q)
            and q not in used
            and result["role"] == role
            and set(result["checks"]) == set(tests),
            "identity",
        )
        used.add(q)
        for name, d in result["checks"].items():
            check(
                set(d) == {"id", "code", "resource", "lease"}
                and d["lease"]
                and identifier(d["id"])
                and d["id"] not in used
                and d["resource"] == digest(tests[name])
                and d["code"] in ({403} if name == "rest" else CODES),
                "unbound denial",
            )
            used.add(d["id"])


def verify_for(item, env):
    path = Path(env["OILGAS_ISOLATION"])
    check(
        path.is_absolute() and not path.resolve().is_relative_to(ROOT.parent),
        "private evidence",
    )
    envelope = read(path)
    report = signed(
        envelope,
        env["OILGAS_VALIDATOR_PUBLIC"],
        "direct-isolation",
        env["OILGAS_LOCATOR"],
    )
    scope = scope_for(item)
    owner, _, actual = inventory(digest(item))
    check(
        item == actual
        and instant(report["started"])
        <= instant(report["completed"])
        <= instant(envelope["body"]["issued"]),
        "scope or chronology",
    )
    verify_report(report, scope, matrix(item, owner))
    return digest(envelope)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seal")
    parser.add_argument("--attempt", type=int, default=1)
    a = parser.parse_args()
    owner, _, item = inventory(a.seal)
    dest = private("ISOLATION")
    if dest.exists():
        print("Existing direct observations", verify_for(item, os.environ))
        return
    key = _key("validator", roots())
    scope = scope_for(item)
    tests = matrix(item, owner)
    started = datetime.now(timezone.utc).isoformat()
    roles = {}
    for role in ROLES:
        token = (
            private_path(role.removeprefix("OILGAS_") + "_OAUTH_FILE")
            .read_text()
            .strip()
        )
        with (
            lease(
                "isolation-" + digest([a.seal, role]),
                "validation",
                binding=scope["serving"],
                attempt=a.attempt,
            ) as hold,
            sf.connect(
                account=os.environ["SNOWFLAKE_ACCOUNT"],
                role=role,
                token=token,
                authenticator="oauth",
                login_timeout=8,
                network_timeout=30,
                client_session_keep_alive=False,
                enable_server_session_keep_alive_auto_detection=False,
                session_parameters=dict(
                    QUERY_TAG="OILGAS_DENIAL_" + uuid4().hex,
                    STATEMENT_TIMEOUT_IN_SECONDS=45,
                    STATEMENT_QUEUED_TIMEOUT_IN_SECONDS=5,
                    USE_CACHED_RESULT=False,
                ),
            ) as con,
        ):
            run = Run(con)
            run.deadline, run.role = hold.deadline, role
            roles[role] = probe(run, token, role, tests, scope, a.attempt, hold)
    report = dict(
        scope=scope,
        roles=roles,
        started=started,
        completed=datetime.now(timezone.utc).isoformat(),
    )
    verify_report(report, scope, tests)
    expires = read(private("INVENTORIES") / a.seal / "validator.json")["body"][
        "expires"
    ]
    put(
        dest,
        _sign(key, "direct-isolation", os.environ["OILGAS_LOCATOR"], expires, report),
    )
    print("Verified restricted roles", verify_for(item, os.environ))


if __name__ == "__main__":
    main()
