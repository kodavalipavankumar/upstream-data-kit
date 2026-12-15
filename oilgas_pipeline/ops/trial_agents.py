"""Execute version-pinned lab cases and retain structured tool evidence locally."""

from pathlib import Path
import json
import re
import tempfile
import time
from ai.release.delivery import named
from ai.release.snapshot import sha
from ai.release.package import pin
from ops.session import OUT, sf, safe_message
from ai.ci.render import render


def deploy(r, t, specs, attempt, existing=()):
    if not re.fullmatch("[a-z0-9_]+", attempt):
        raise ValueError("attempt")
    result = {}
    for name, spec in specs.items():
        if not re.fullmatch("[A-Z0-9_]+", name) or "$$" in spec:
            raise ValueError("agent specification")
        fqn = t.ai + "." + name
        try:
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "agent_spec.yaml"
                p.write_bytes(spec.encode())
                stage = f"@{t.db}.OPS.WORK_{t.release}/{attempt}/agents/{name.lower()}/"
                r.sql(
                    f"put '{p.resolve().as_uri()}' {stage} auto_compress=false overwrite=false"
                ).fetchall()
                dest = Path(tmp) / "received"
                dest.mkdir()
                r.sql(f"get {stage}agent_spec.yaml '{dest.as_uri()}/'").fetchall()
                if sha(dest / p.name) != sha(p):
                    raise ValueError("staged agent drift")
                if name not in existing:
                    r.sql(f"create agent {fqn} from specification $$" + spec + "$$")

                def versions():
                    return r.rows("show versions in agent " + fqn)

                rows = versions()
                if any(x.get("name") == "LIVE" for x in rows) or named(rows) == {
                    "VERSION$1"
                }:
                    r.sql(f"alter agent {fqn} commit")
                before = named(versions())
                r.sql(f"alter agent {fqn} add version from {stage}")
                after = named(versions())
                cmd, _ = pin(t, name, before, after)
                r.sql(cmd)
                (version,) = after - before
                result[name] = dict(version=version, sha256=sha(p), query=r.cur.sfqid)
                print(name, version, r.cur.sfqid, flush=True)
        except sf.Error as e:
            print(name, safe_message(e), r.cur.sfqid, flush=True)
            raise
    (OUT / (attempt + ".json")).write_text(json.dumps(result, indent=2))
    return result


def agents(t, **kw):
    return {
        k.split("/")[1].upper(): v
        for k, v in render(t, **kw).items()
        if k.endswith("agent_spec.yaml")
    }


def ask(r, t, budget, op, name, version, question, cap=95):
    if not re.fullmatch("[A-Za-z0-9_-]{1,80}", op):
        raise ValueError("operation")
    if not re.fullmatch(
        "VERSION[$][2-9][0-9]*|VERSION[$]1[0-9]+", version
    ) or not re.fullmatch("[A-Z0-9_]+", name):
        raise ValueError("pin")
    path = OUT / (op + ".json")
    if path.exists():
        raise ValueError("attempt in use")
    body = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": question}]}]
    }
    budget.reserve(op, "inference", cap)
    start = time.monotonic()
    data = r.sql(
        "select snowflake.cortex.data_agent_run(?,?)"
        if getattr(getattr(r, "con", None), "is_pyformat", True) is False
        else "select snowflake.cortex.data_agent_run(%s,%s)",
        params=(t.ai + "." + name + "!" + version, json.dumps(body)),
    ).fetchone()[0]
    elapsed = time.monotonic() - start
    obj = json.loads(data) if isinstance(data, str) else data
    blocks = [x for x in obj.get("content", []) if x["type"] != "thinking"]
    obj["content"] = blocks
    tools = [
        (b["tool_result"].get("name"), b["tool_result"].get("status"))
        for b in blocks
        if b["type"] == "tool_result"
    ]
    usage = obj.get("metadata", {}).get("usage", {}).get("limits", [])
    record = dict(
        name=name,
        version=version,
        question=question,
        role=r.role,
        query=r.cur.sfqid,
        elapsed=elapsed,
        answer=obj,
    )
    with path.open("x", encoding="utf8") as f:
        json.dump(record, f)
    print(
        op,
        obj.get("status"),
        obj.get("code"),
        str(obj.get("message", ""))[:160],
        tools,
        round(elapsed, 2),
        usage,
        r.cur.sfqid,
        flush=True,
    )
    return record
