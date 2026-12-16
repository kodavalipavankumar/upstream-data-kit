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
from ai.orchestration.passages import Passage
from ai.orchestration.explicit import answer, Evidence, ALLOWED
from ai.orchestration.planning import CortexPlanner, validate_plan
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
    identity: tuple[tuple[str, str], ...] = ()


def extract_sql(run, target, agent, response, *, allowed=None, attest=None, since=None):
    """Join actual tool output and the restricted identity's query history. Never re-run generated SQL."""
    if (
        response.get("status") != "completed"
        or response.get("warnings")
        or response.get("error")
    ):
        raise ValueError("incomplete")
    if allowed is None:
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
        if tool["name"] != "system_execute_sql" and not (
            attest
            and tool.get("type") == "cortex_analyst_text_to_sql"
            and any(
                isinstance(x.get("json"), dict) and "result_set" in x["json"]
                for x in tool["content"]
            )
        ):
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
            or type(meta["numRows"]) is not int
            or meta.get("partition", 0) != 0
            or meta["numRows"] != len(table.get("data", []))
        ):
            raise ValueError("incomplete specialist SQL")
        if not re.fullmatch("[0-9a-f-]{36}", q):
            raise ValueError("query")
        aliases = attest(raw["sql"]) if attest else None
        (row,) = run.sql(
            f"""select role_name,warehouse_name,execution_status,rows_written_to_result,sha2(query_text,256)
            from table({target.db}.information_schema.query_history_by_user(result_limit=>1000))
            where query_id=%s"""
            + (" and start_time >= %s" if since is not None else ""),
            params=(q, since) if since is not None else (q,),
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
        history = run.cur.sfqid
        cols = [x["name"].upper() for x in meta["rowType"]]
        if (
            not cols
            or aliases
            and cols != aliases
            or len(set(cols)) != len(cols)
            or any(len(line) != len(cols) for line in table.get("data", []))
        ):
            raise ValueError("ambiguous columns")
        from ops.traces import scan_result

        scan = scan_result(run, q, cols, table.get("data", []))
        statements.append(
            dict(
                query=q,
                sql=sql,
                history=history,
                result_scan=scan,
                view=view,
                fields=cols,
                **(
                    {"attested_aliases": aliases, "executed_sql": raw["sql"]}
                    if aliases
                    else {}
                ),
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
            target.release in ("R0001", "R0002")
            and target.env == "PROD"
            or target.release == "R0001"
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
        self.route_via_master = False
        self.receipts: dict[str, dict] = {}
        self.observed: dict[str, Evidence] = {}
        self.lock = Lock()
        self.used = False
        self.deadline: float | None = None

    def check(self, r):
        if self.deadline is not None and hasattr(r, "deadline"):
            r.deadline = min(r.deadline or self.deadline, self.deadline)
        role = self.m["role"]
        r.sql("use secondary roles none")
        if role not in {
            "OILGAS_DEV_VALIDATOR",
            "OILGAS_VALIDATOR",
            "OILGAS_PROD_CONSUMER",
            "OILGAS_STRUCTURED_ONLY",
            "OILGAS_DOCS_ONLY",
        } or role.startswith("OILGAS_DEV_") != (self.t.env == "DEV"):
            raise PermissionError("unauthorized role")
        if r.role != role or r.sql(
            "select current_user(),current_role()"
        ).fetchone() != (self.m["principal"], role):
            raise PermissionError("identity")
        if self.authorize(r, self.m) is not True:
            raise PermissionError("stale release or authority")

    async def ask(self, question, as_of, *, context=None, timeout=115):
        """Resolve a bounded typed scope without accepting SQL or resource identifiers from callers."""
        from ai.orchestration.discovery import discover, resolve

        started = monotonic()
        if not 0 < timeout <= 120:
            raise ValueError("request deadline")
        self.deadline = started + timeout
        if self.used:
            raise PermissionError("request already consumed")
        prompt = question
        if context:
            if (
                context.get("principal") != self.m["principal"]
                or context.get("release") != self.t.release
                or context.get("manifest") != digest(self.m)
                or context.get("role") != self.m["role"]
            ):
                raise PermissionError("conversation scope")
            prompt = json.dumps(dict(previous=context["scope"], turn=question))
        if "capabilities" in self.m:
            from ai.orchestration.execution import investigate

            self.used = True
            return await investigate(
                self, question, as_of, context["scope"] if context else {}
            )
        if self.t.env == "PROD":
            raise PermissionError("missing sealed registry")
        with self.session() as r:
            self.check(r)
            selection = discover(r, self.t, self.m, prompt, self.reserve, self.model)
            self.receipts["selection"] = selection.receipt
            tasks, bridge, proof, packet = resolve(
                r, self.t, self.m, selection.output, as_of
            )
            self.check(r)
        if not tasks:
            self.used = True
            return dict(
                status="AMBIGUOUS"
                if selection.output["decision"] == "clarify"
                else "UNSUPPORTED",
                request=selection.receipt["request"],
                evidence={},
                calls=0,
                receipts=self.receipts,
            )
        if packet:
            from ai.release.snapshot import canonical
            from ai.knowledge.catalog import POLICY

            if (
                len(canonical(packet)) > POLICY["max_context_bytes"]
                or len(packet["bindings"]) > POLICY["max_terms"]
            ):
                raise ValueError("knowledge bounds")
            self._resolved_packet = digest(packet)
        remaining = timeout - (monotonic() - started)
        if remaining <= 0:
            raise TimeoutError("selection consumed investigation window")
        result = await self.execute(
            prompt, tasks, bridge=bridge, packet=packet, timeout=remaining
        )
        result["selection"] = selection.receipt["request"]
        result["scope_proof"] = proof
        return result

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
        self.deadline = min(
            self.deadline or monotonic() + timeout, monotonic() + timeout
        )
        if not contracts or not contracts.keys() <= ALLOWED:
            raise PermissionError("specialist")
        for k, c in contracts.items():
            if isinstance(c, Passage):
                if (
                    k != "DOCUMENTS_AGENT"
                    or "VOLVE_AGENT" not in contracts
                    or (
                        self.t.env == "PROD"
                        and self.t.release not in ("R0007", "R0008")
                        and not self.m.get("review_digest")
                    )
                ):
                    raise PermissionError("unscoped report")
                continue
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
                if isinstance(c, Passage):
                    text = prompt + "\n" + c.instruction()
                else:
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
                    if c.identity:
                        text += (
                            " Filter and return each of these dimensions unchanged in that same row: "
                            + json.dumps(dict(c.identity))
                            + "."
                        )
                self.reserve("agent", sub)
                started = monotonic()
                if r.deadline is not None and monotonic() >= r.deadline:
                    raise TimeoutError("deadline")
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
                    role=r.role,
                    principal=digest(self.m["principal"]),
                    environment=self.t.env,
                    release=self.t.release,
                    version=pin,
                    provider="Snowflake Cortex",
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
                if isinstance(c, Passage):
                    if statements:
                        raise ValueError("document specialist executed SQL")
                    citations = c.verify(r, self.t, self.m, body, rec)
                    self.check(r)
                    value = Evidence(
                        self.t.release,
                        self.m["data"],
                        self.m["corpus"],
                        self.t.ai + "." + name,
                        pin,
                        outer,
                        "reported observation",
                        None,
                        "",
                        "report",
                        c.well,
                        c.period,
                        (c.doc,),
                        "cited passages",
                        c.claim,
                        citations=citations,
                    )
                    with self.lock:
                        if not outer or outer in self.observed:
                            raise ValueError("replay")
                        self.observed[outer] = value
                    return value
                (statement,) = [
                    s
                    for s in statements
                    if s["view"] == view
                    and c.field in s["fields"]
                    and len(s["rows"]) == 1
                ]
                if any(
                    k not in statement["fields"]
                    or statement["rows"][0][statement["fields"].index(k)] != expected
                    for k, expected in c.identity
                ):
                    raise ValueError("wrong entity")
                cell = statement["rows"][0][statement["fields"].index(c.field)]
                if cell is None:
                    ((ref,),) = r.sql(c.sql, params=c.params or None).fetchall()
                    if (
                        ref is not None
                        or not r.cur.sfqid
                        or r.cur.sfqid == statement["query"]
                    ):
                        raise ValueError("no-data mismatch")
                    rec["reference"] = r.cur.sfqid
                    self.check(r)
                    empty = Evidence(
                        self.t.release,
                        self.m["data"],
                        self.m["corpus"],
                        self.t.ai + "." + name,
                        pin,
                        statement["query"],
                        c.metric,
                        None,
                        c.unit,
                        c.grain,
                        c.well,
                        c.period,
                        (view, r.cur.sfqid),
                        "no matching measurement",
                        "measurement",
                        status="NO_DATA",
                    )
                    with self.lock:
                        if empty.query in self.observed:
                            raise ValueError("replay")
                        self.observed[empty.query] = empty
                    return empty
                number = Decimal(str(cell))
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
                    (view, reference)
                    + tuple(v for k, v in c.identity if k == "PDF_DOC_ID"),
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
                    r,
                    self.model,
                    lambda: self.reserve("planning", args[0]),
                    outputs={
                        k: dict(
                            evidence=c.claim, dependency="VOLVE_AGENT", grain="report"
                        )
                        if isinstance(c, Passage)
                        else dict(
                            evidence="measurement",
                            metric=c.metric,
                            grain=c.grain,
                            period=c.period,
                            unit=c.unit,
                            entity=dict(c.identity),
                        )
                        for k, c in contracts.items()
                    },
                )
                started = monotonic()
                raw = planner(*args)
                self.check(r)
                rec = self.receipts["plan" + str(len(self.receipts))] = {
                    **planner.receipts[-1],
                    "elapsed": monotonic() - started,
                    "role": r.role,
                    "release": self.t.release,
                    "decision": raw["decision"],
                    "synthesis": raw["synthesis"],
                    "tasks": [
                        {k: v for k, v in task.items() if k != "objective"}
                        for task in raw["tasks"]
                    ],
                }
                try:
                    parsed = validate_plan(
                        raw, args[0], args[2], args[3], binding=bool(packet)
                    )
                    if any(
                        t.evidence
                        != getattr(contracts[t.agent], "claim", "measurement")
                        for t in parsed.tasks
                    ) or len({t.agent for t in parsed.tasks}) != len(parsed.tasks):
                        raise ValueError("unavailable specialist output")
                    if (
                        parsed.decision == "execute"
                        and not args[-1]
                        and {t.agent for t in parsed.tasks} != set(contracts)
                    ):
                        raise ValueError("missing selected objective")
                    if (
                        "DOCUMENTS_AGENT" in contracts
                        and parsed.decision == "execute"
                        and parsed.synthesis != "incident"
                    ):
                        raise ValueError("missing incident binding")
                    if (
                        bridge
                        and parsed.decision == "execute"
                        and parsed.synthesis != "mapped_water_proxy"
                    ):
                        raise ValueError("missing reconciliation")
                except ValueError as exc:
                    rec["invalid"] = str(exc)
                    raise
                return raw

        async def specialist(*args):
            from snowflake.connector import Error

            try:
                return await asyncio.to_thread(solve, *args)
            except Error as exc:
                if exc.errno in (604, 605):
                    self.receipts.setdefault(args[-1], {}).update(
                        query=exc.sfqid, cancelled=exc.errno == 604, code=exc.errno
                    )
                    raise TimeoutError("statement interrupted") from exc
                raise RuntimeError("Snowflake specialist call failed") from exc
            except (KeyError, ValueError, TypeError) as exc:
                if args[-1] in self.receipts:
                    self.receipts[args[-1]].setdefault(
                        "failure",
                        str(exc)
                        if type(exc) is ValueError and len(str(exc)) < 60
                        else type(exc).__name__,
                    )
                raise
            except ArithmeticError as exc:
                raise ValueError("invalid result type") from exc

        result = await answer(
            question,
            dict(self.m, approved_packets=[self._resolved_packet])
            if hasattr(self, "_resolved_packet")
            else self.m,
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
