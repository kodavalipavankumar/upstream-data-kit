"""Bounded application entry point for independently attested specialist measurements."""

import asyncio
import json
import re
from dataclasses import dataclass, asdict
from decimal import Decimal
from hashlib import sha256
from threading import Lock
from time import monotonic
from typing import Callable
from ai.orchestration.explicit import answer, Evidence, ALLOWED
from ai.orchestration.planning import CortexPlanner
from ai.ci.semantic import views
from ai.ci.render import read
from ai.release.snapshot import digest


@dataclass(frozen=True)
class Measurement:
    """Trusted application contract, never taken from the text or a plan."""

    metric: str
    view: str
    field: str
    unit: str
    grain: str
    sql: str
    params: tuple
    period: tuple = ()
    well: str = ""
    filing: str = ""


def extract_sql(run, target, agent, response):
    """Join actual tool output and the restricted identity's query history. Never re-run generated SQL."""
    if (
        response.get("status") != "completed"
        or response.get("warnings")
        or response.get("error")
    ):
        raise ValueError("incomplete")
    resources = views(target)
    allowed = {
        resources[k]["name"] for k in read("agents/registry.yaml")[agent]["views"]
    }
    calls = {}
    outputs = set()
    statements = []
    for part in response["content"]:
        if part["type"] == "tool_use":
            tool = part["tool_use"]
            key = tool["tool_use_id"]
            if not key or key in calls:
                raise ValueError("duplicate call")
            calls[key] = tool["name"]
        if part["type"] != "tool_result":
            continue
        tool = part["tool_result"]
        key = tool["tool_use_id"]
        if (
            key in outputs
            or calls.get(key) != tool["name"]
            or tool["status"] != "success"
        ):
            raise ValueError("failed or misbound tool")
        outputs.add(key)
        if any(
            isinstance(x.get("json"), dict) and x["json"].get("error")
            for x in tool["content"]
        ):
            raise ValueError("tool payload error")
        if tool["name"] != "system_execute_sql":
            continue
        (raw,) = [x["json"] for x in tool["content"] if x["type"] == "json"]
        q = raw["query_id"]
        table = raw["result_set"]
        meta = table["resultSetMetaData"]
        view = raw["semantic_model_path"].upper()
        if (
            not q
            or view not in allowed
            or table["statementHandle"] != q
            or meta["numRows"] != len(table.get("data", []))
        ):
            raise ValueError("incomplete specialist SQL")
        if not re.fullmatch("[0-9a-f-]{36}", q):
            raise ValueError("query")
        (row,) = run.sql(
            f"""select role_name,warehouse_name,execution_status,rows_produced,sha2(query_text,256)
            from table({target.db}.information_schema.query_history_by_user(result_limit=>1000))
            where query_id=%s""",
            params=(q,),
        ).fetchall()
        sql = sha256(raw["sql"].encode()).hexdigest()
        if row != (
            run.role,
            f"OILGAS_{target.env}_QUERY_WH",
            "SUCCESS",
            meta["numRows"],
            sql,
        ):
            raise ValueError("history mismatch")
        cols = [x["name"].upper() for x in meta["rowType"]]
        if (
            not cols
            or len(set(cols)) != len(cols)
            or any(len(line) != len(cols) for line in table.get("data", []))
        ):
            raise ValueError("ambiguous columns")
        statements.append(
            dict(
                query=q,
                sql=sql,
                history=run.cur.sfqid,
                view=view,
                fields=cols,
                rows=table.get("data", []),
            )
        )
    if calls.keys() != outputs:
        raise ValueError("missing tool result")
    return statements


class Investigation:
    """Create per request. session() must open a fresh authenticated connection as the original user."""

    def __init__(
        self,
        target,
        manifest,
        session: Callable,
        authorize: Callable,
        reserve: Callable,
        *,
        prefix="",
        model="claude-sonnet-4-6",
    ):
        if (
            target.release == "R0001"
            or target.release != manifest["release"]
            or manifest["namespace"] != target.ai
        ):
            raise PermissionError("deployment")
        if prefix and (target.env != "DEV" or not re.fullmatch("E[1-6]_", prefix)):
            raise PermissionError("prefix")
        self.t, self.m, self.session, self.reserve, self.authorize = (
            target,
            manifest,
            session,
            reserve,
            authorize,
        )
        self.prefix, self.model = prefix, model
        self.receipts: dict[str, dict] = {}
        self.observed: dict[str, Evidence] = {}
        self.lock = Lock()
        self.used = False

    def check(self, r):
        role = self.m["role"]
        r.sql("use secondary roles none")
        if role not in {
            "OILGAS_DEV_VALIDATOR",
            "OILGAS_VALIDATOR",
            "OILGAS_PROD_CONSUMER",
        } or role.startswith("OILGAS_DEV_") != (self.t.env == "DEV"):
            raise PermissionError("unauthorized role")
        if r.role != role or r.sql(
            "select current_user(),current_role()"
        ).fetchone() != (self.m["principal"], role):
            raise PermissionError("identity")
        if self.authorize(r, self.m) is not True:
            raise PermissionError("stale release or authority")

    async def execute(
        self,
        question,
        contracts,
        *,
        packet=None,
        bridge=None,
        context=None,
        timeout=115,
    ):
        if self.used:
            raise PermissionError("request already consumed")
        self.used = True
        if not contracts or not contracts.keys() <= ALLOWED:
            raise PermissionError("specialist")
        for k, c in contracts.items():
            if c.view not in read("agents/registry.yaml")[k][
                "views"
            ] or not re.fullmatch("[A-Z][A-Z0-9_]*", c.field):
                raise PermissionError("unapproved metric")

        def solve(name, prompt, sub):
            with self.session() as r:
                self.check(r)
                pin = self.m["versions"][name]
                if not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", pin):
                    raise PermissionError("pin")
                endpoint = self.t.ai + "." + self.prefix + name + "!" + pin
                c = contracts[name]
                view = views(self.t)[c.view]["name"]
                text = (
                    prompt
                    + "\nYour assigned measurement only. Use "
                    + view
                    + " and execute SQL. Other domains are assigned separately. Return one row with the requested value aliased "
                    + c.field
                    + " in "
                    + c.unit
                    + " at "
                    + c.grain
                    + " grain. No chart."
                )
                self.reserve("agent", sub)
                started = monotonic()
                raw = r.sql(
                    "select snowflake.cortex.data_agent_run(%s,%s)",
                    params=(
                        endpoint,
                        json.dumps(
                            {
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": [{"type": "text", "text": text}],
                                    }
                                ]
                            }
                        ),
                    ),
                ).fetchone()[0]
                outer = r.cur.sfqid
                body = json.loads(raw) if isinstance(raw, str) else raw
                rec = dict(
                    query=outer,
                    agent=name,
                    endpoint=endpoint,
                    elapsed=monotonic() - started,
                    input=digest(text),
                    output=digest(body),
                    usage=body.get("metadata", {}).get("usage"),
                    model=body.get("metadata", {}).get("orchestration_model"),
                )
                self.receipts[sub] = rec
                rec["tools"] = [
                    (
                        tr.get("name"),
                        tr.get("status"),
                        any(
                            isinstance(a.get("json"), dict)
                            and bool(a["json"].get("error"))
                            for a in tr.get("content", [])
                        ),
                    )
                    for block in body.get("content", [])
                    if (tr := block.get("tool_result"))
                ]
                try:
                    statements = extract_sql(r, self.t, name, body)
                except (ValueError, KeyError, TypeError) as e:
                    rec["failure"] = (
                        str(e)
                        if type(e) is ValueError
                        and str(e)
                        in {
                            "incomplete",
                            "duplicate call",
                            "failed or misbound tool",
                            "tool payload error",
                            "incomplete specialist SQL",
                            "history mismatch",
                            "ambiguous columns",
                            "missing tool result",
                        }
                        else "unverifiable response"
                    )
                    raise
                rec["queries"] = [{**s, "rows": digest(s["rows"])} for s in statements]
                (statement,) = [
                    s
                    for s in statements
                    if s["view"] == view
                    and c.field in s["fields"]
                    and len(s["rows"]) == 1
                ]
                number = Decimal(
                    statement["rows"][0][statement["fields"].index(c.field)]
                )
                if not number.is_finite():
                    raise ValueError("invalid value")
                ((independent,),) = r.sql(c.sql, params=c.params or None).fetchall()
                reference = r.cur.sfqid
                rec["reference"] = reference
                if (
                    independent is None
                    or not reference
                    or reference == statement["query"]
                    or abs(number - Decimal(str(independent))) > Decimal("1e-7")
                ):
                    raise ValueError("independent reference disagrees")
                self.check(r)
                value = Evidence(
                    self.t.release,
                    self.m["data"],
                    self.m["corpus"],
                    self.t.ai + "." + name,
                    pin,
                    statement["query"],
                    c.metric,
                    float(number),
                    c.unit,
                    c.grain,
                    c.well,
                    c.period,
                    (view, reference),
                    "complete",
                    "measurement",
                    filing=c.filing,
                )
                with self.lock:
                    if value.query in self.observed:
                        raise ValueError("replay")
                    self.observed[value.query] = value
                return value

        def plan(*args):
            with self.session() as r:
                self.check(r)
                planner = CortexPlanner(
                    r, self.model, lambda: self.reserve("planning", args[0])
                )
                raw = planner(*args)
                self.receipts["plan" + str(len(self.receipts))] = planner.receipts[-1]
                return raw

        async def specialist(*args):
            from snowflake.connector import Error

            try:
                return await asyncio.to_thread(solve, *args)
            except Error as exc:
                raise RuntimeError("Snowflake specialist call failed") from exc
            except ArithmeticError as exc:
                raise ValueError("invalid result type") from exc

        result = await answer(
            question,
            self.m,
            set(contracts),
            specialist,
            self.observed.get,
            planner=plan,
            packet=packet,
            bridge=bridge,
            timeout=timeout,
            context=context,
        )
        with self.session() as r:
            self.check(r)
        result["evidence"] = {k: asdict(v) for k, v in result["evidence"].items()}
        return {**result, "receipts": self.receipts.copy(), "manifest": digest(self.m)}
