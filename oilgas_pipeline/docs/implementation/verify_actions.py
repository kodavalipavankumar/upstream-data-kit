"""Rejoin the private deployment receipts and development regressions. No gate write."""

from pathlib import Path
from hashlib import sha256
from zipfile import ZipFile
import sys
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from docs.implementation.score_primary import (
    ROOT,
    cases,
    load,
    digest,
    matrix,
    corpus,
    truth,
    equivalent,
    Target,
    route_proof,
    citation_proof,
)  # noqa: E402

from ai.release.snapshot import sha  # noqa: E402

assert __debug__


def water_chart(blocks):
    import json

    (use,) = [
        r["tool_use"]
        for r in blocks
        if r.get("tool_use", {}).get("name") == "data_to_chart"
    ]
    (source,) = [
        r["tool_result"]
        for r in blocks
        if r.get("tool_result", {}).get("tool_use_id") == use["input"]["tool_result_id"]
    ]
    (generated,) = [
        r["tool_result"]
        for r in blocks
        if r.get("tool_result", {}).get("tool_use_id") == use["tool_use_id"]
    ]
    (output,) = [
        r["chart"]
        for r in blocks
        if r.get("chart", {}).get("tool_use_id") == use["tool_use_id"]
    ]
    assert (
        source["name"] == "system_execute_sql"
        and generated["name"] == "data_to_chart"
        and source["status"] == generated["status"] == "success"
    )
    spec = json.loads(output["chart_spec"])
    assert spec == json.loads(generated["content"][0]["json"]["charts"][0])
    assert not {"transform", "href", "url"} & set(spec) and set(spec["data"]) == {
        "values"
    }
    x = spec["encoding"]["x"]
    y = spec["encoding"]["y"]
    assert (
        x["type"] == "quantitative"
        and x["field"] == "PERIOD_WATER_CUT"
        and x["scale"]["domain"] == [0, 1]
    )
    assert (
        x["axis"]["format"].endswith("%") and "water cut" in x["axis"]["title"].lower()
    )
    assert (
        y["field"] == "WELLBORE_NORM"
        and y["type"] == "nominal"
        and y["axis"]["title"] == "Wellbore"
    )
    assert equivalent(
        truth["water"][1],
        [[v["WELLBORE_NORM"], v["PERIOD_WATER_CUT"]] for v in spec["data"]["values"]],
    )
    print("DEV water chart matched all seven wellbores, typed source, axis and scale")


def deployment(run, suffix, rid, expected, count):
    job = load(run)
    assert job["rid"] == rid and job["conclusion"] == "success" and not job["failed"]
    assert digest(job["sha"]) == expected and "Deploy full DEV graph" in job["stages"]
    record = load("deployment" + suffix)
    assert (
        record["state"] == "CANDIDATE"
        and record["semantic_queries"] == count
        and record["documents"] == 7
    )
    assert set(record["dbt"]) == {"manifest", "results", "graph"}
    assert len(record["versions"]) == 9 and set(record["versions"].values()) == {
        "VERSION$3"
    }
    print(rid, job["run"], record["closure"], "verified SQL examples", count)
    return record


def regression(t, deployment, tag, expected, late=None):
    r = load(tag + "-evidence")
    assert (
        digest(r) == expected
        and r["development_regression"]
        and r["matrix"] == digest(list(matrix(release=True)))
    )
    for k, pin in r["versions"].items():
        assert (
            pin
            == deployment["versions"][k]
            == r["before"][k]["version"]
            == r["after"][k]["version"]
        )
        assert r["before"][k]["spec"] == r["after"][k]["spec"]
        if late:
            assert late["pins"][k]["spec"] == r["before"][k]["spec"]
    events = dict(r["events"])
    if late:
        assert len(late["late"]["rows"]) >= len(events["VOLVE_AGENT"]["rows"])
        events["VOLVE_AGENT"] = late["late"]
    matched = set()
    routes = set()
    cited = set()
    seen = set()
    for key, receipt in sorted(r["timings"].items()):
        c = receipt["job"]["case"]
        assert c not in seen and cases[c]["split"] == "development"
        seen.add(c)
        assert receipt["job"] == list(matrix(release=True))[receipt["index"]]
        if "error" in receipt:
            print(c, "request failed")
            continue
        response = load(key)
        assert (
            digest(response) == receipt["response"]
            and receipt["query"] == response["query"]
        )
        assert response["role"] == "OILGAS_DEV_VALIDATOR"
        if len(r["threads"].get(key, [])) != 1:
            print(c, "missing unique child")
            continue
        (thread,) = r["threads"][key]
        try:
            proof = route_proof(t, response, events, r["versions"], thread=thread)
        except (ValueError, KeyError, PermissionError) as e:
            print(c, "route evidence rejected", type(e).__name__)
            continue
        if proof["child"].removesuffix("_AGENT") not in cases[c]["routes"]:
            print(c, "wrong route")
            continue
        routes.add(c)
        if "search" in cases[c]["require"]:
            try:
                citations = citation_proof(response, thread, corpus)
            except (ValueError, KeyError):
                print(c, "missing citation chain")
            else:
                assert citations
                cited.add(c)
        blocks = thread["sql"]["messages"][0]["message_payload"]["content"]
        if tag == "regress15h" and c == "OG003":
            water_chart(blocks)
        for block in blocks:
            tool = block.get("tool_result", {})
            if tool.get("name") != "system_execute_sql":
                continue
            item = tool["content"][0]["json"]
            table = item["result_set"]
            names = [col["name"] for col in table["resultSetMetaData"]["rowType"]]
            rows = [dict(zip(names, row, strict=True)) for row in table.get("data", [])]

            def numeric(x):
                return None if x is None else float(x)

            for codes, ref, fields in (
                (("OG003", "OG050"), "water", ["WELLBORE_NORM", "PERIOD_WATER_CUT"]),
                (("OG010",), "gap", ["MONITORED_WELL", "AVG_GAP_HOURS"]),
                (("OG051",), "suppliers", ["INGREDIENT_RECORDS"]),
                (("OG033",), "mass", ["INGREDIENT_NAME", "REPORTED_MASS_LB"]),
            ):
                if c in codes and set(fields) <= set(names):
                    projection = [
                        [row[n] for n in fields[:-1]] + [numeric(row[fields[-1]])]
                        for row in rows
                    ]
                    if equivalent(truth[ref][1], projection):
                        matched.add(c)
            if c == "OG018":
                (row,) = rows
                assert (
                    row["HFTS_WELL_ID"] == "B3H"
                    and row["MATCH_STATUS"] == "INSUFFICIENT_EVIDENCE"
                )
                assert (
                    row["MAPPED_STAGES_VALUE"] is None
                    and row["GAL_PER_MAPPED_STAGE"] is None
                )
        print(
            c,
            proof["child"],
            len(proof["queries"]),
            "reference match" if c in matched else "no numerical grade",
        )
    print(
        tag,
        len(seen),
        "responses",
        len(routes),
        "routes",
        len(cited),
        "citation chains",
        len(matched),
        "matching projections",
    )
    return seen, routes, cited, matched


readback = load("readback15i")
assert (
    digest(readback)
    == "d13eb3d40bfbce6562f046b28ac4bd7c25270dcf04ef49dc84e8a69fb4344d85"
)
assert readback["sql"] and readback["search"] and readback["corpus"] == digest(corpus)
assert set(readback["locations"].values()) == {
    "normalized lines 1-67",
    "normalized lines 68-138",
}
observed = load("mass15i")
assert (
    digest(observed)
    == "babec8ea651e27c018a0d0a1cb34170c93a14675301507ae9316f43942d0eccf"
)
assert observed["mass"][2] == [[0, 0]]
assert equivalent(
    truth["mass"][1],
    [
        [name, mass]
        for well, name, n, mass in observed["SV07"][2]
        if well == "B2H" and n > 0
    ],
)
assert equivalent(truth["water"][1], [[row[0], row[3]] for row in observed["SV01"][2]])
d5 = deployment(
    "actions15hb",
    "15h",
    "R0005",
    "f481e29ba600bea2400b8ae3f08c2e6d78af0f4ec397218c4b78b234a1cb1ef5",
    18,
)
assert digest(d5) == "1200cd3eaaf586c906781861888456035d3c5f672de8a4d9f38dced18e5caa56"
assert {k: v["version"] for k, v in readback["pins"].items()} == d5["versions"]
all5, route5, cite5, num5 = regression(
    Target("DEV", "R0005"),
    d5,
    "regress15h",
    "1f41403c19dc8b0fc398a18c7e506c12a406d28fcb033292e752073770b78ba7",
    readback,
)
assert (
    len(all5) == 8
    and all5 - route5 == {"OG050"}
    and cite5 == {"OG015"}
    and num5 == {"OG003", "OG010", "OG051"}
)

worker = load("worker15i")
assert (
    digest(worker) == "d16f4614cfb2d2341b157645758d08a1de8be9ae7303592b60be3afd7f36d297"
)
assert worker["prior"] == worker["restored"] != worker["fixture"]
for name, rel in (
    ("probe", "probe.js"),
    ("contract", "tools.json"),
    ("input", ".wrangler/v3-contract-change.js"),
):
    local = ROOT / "mcp_worker" / rel
    if sha(local) != worker[name].lower():
        # The historical Windows upload used CRLF. Require both its exact receipt
        # and the matching Git blob from the original distribution.
        with ZipFile(ROOT.parent / ".local/git-migration/original-workspace.zip") as z:
            original = z.read(local.relative_to(ROOT.parent).as_posix())
        assert sha256(original).hexdigest() == worker[name].lower()
        blob = subprocess.check_output(
            ["git", "show", "c610cd51550cbfc41eda7329b231286f7a7b6784:"
                + local.relative_to(ROOT.parent).as_posix()], cwd=ROOT
        )
        assert blob == original.replace(b"\r\n", b"\n")
        if local.read_bytes() != blob:
            print("Historical Worker receipt only. Current component requires live revalidation", rel)
assert all(
    worker[k] is True
    for k in [
        "discoveryDenied",
        "cachedCallDenied",
        "revoked",
        "after_discovery",
        "after_denial",
        "after_invalidArguments",
        "after_unlistedDenied",
        "after_clientDeadline",
        "after_expiry",
        "after_revocation",
    ]
)
assert worker["after_initial"] == "first check failed"
agent = load("mcpfinal15f_agent")
assert (
    agent["role"] == "OILGAS_DEV_VALIDATOR"
    and digest(agent["query"])
    == "10884ff043905e4a84a20ab37a869a7f8bb3763e37cb238c1d8cbbf291a5a9a2"
)
tools = [
    a["tool_result"] for a in agent["answer"]["content"] if a["type"] == "tool_result"
]
for name, expected in [
    ("lookup_glossary", "True vertical depth"),
    ("get_reference", "Measured depth follows the path."),
]:
    assert any(
        name in tool["name"]
        and tool["status"] == "success"
        and expected in str(tool["content"])
        for tool in tools
    )
print(
    "Worker listing and stale dispatch denied, initial recovery failed, fresh OAuth passed. Earlier Snowflake synthetic call verified separately."
)

d6 = deployment(
    "actions15ib",
    "15i",
    "R0006",
    "954db986f94811c04eeddd7a6dea31afd17ee8299f2fc01888743c01eb907f1e",
    22,
)
assert digest(d6) == "8b7cfdf37c4835793999723efea6a8f2da9db2da0b220bb1c1443578877602ad"
assert d6["dbt_counts"] == {
    "PASS": "165",
    "TOTAL": "165",
    **dict.fromkeys(["ERROR", "WARN", "SKIP", "OP", "REUSED"], "0"),
}
expected = ROOT / "reports/runtime/actions15i-expected"
cfg = load("candidate", expected)
versions = load("versions15i")
assert (
    digest(versions)
    == "c4bb7fd3a65df31539c7dbe5fccee46bfecb6bef68a0e9c87f043463816a8196"
)
assert (
    cfg["commit"] == load("actions15ib")["sha"]
    and cfg["environment"] == "DEV"
    and cfg["release"] == "R0006"
)
assert digest(cfg) == d6["artifact"] == versions["artifact"]
assert (
    len(cfg["inputs"]) == 162
    and len(cfg["rendered"]) == 32
    and cfg["corpus"] == digest(corpus)
)
for rel, checksum in cfg["rendered"].items():
    assert sha(expected / "rendered" / rel) == checksum
assert len(versions["views"]) == len(set(versions["views"])) == 18 and all(
    v.endswith("_SV") for v in versions["views"]
)
assert {k: v["version"] for k, v in versions["pins"].items()} == d6["versions"]
assert (
    versions["hfts2"]["status"] == "OK"
    and versions["completions"]["status"] == "INVALID"
)
print(
    "R0006 artifact rebuilt from clean commit, 165 dbt entries, 18 deployed views and 9 versions, resolver verified"
)

seen6, route6, cite6, num6 = regression(
    Target("DEV", "R0006"),
    d6,
    "regress15i",
    "efc94a4da387b0ecce828538625061e0def240a8c09324b24beebd74cf241338",
)
assert (
    seen6 == {"OG016", "OG033", "OG050"}
    and route6 == {"OG016", "OG033"}
    and cite6 == {"OG016"}
    and num6 == {"OG033"}
)
r6 = load("regress15i-evidence")
for k, timing in r6["timings"].items():
    if timing["job"]["case"] == "OG016":
        thread = r6["threads"][k][0]
        response = load(k)
        refs = citation_proof(response, thread, corpus)
        blocks = thread["sql"]["messages"][0]["message_payload"]["content"]
        (sql,) = [
            x["tool_result"]
            for x in blocks
            if x.get("tool_result", {}).get("name") == "system_execute_sql"
        ]
        assert sql["content"][0]["json"]["result_set"]["data"] == [
            ["15_9_19_BT2_1998_01_11", "1998-01-11", "30196d093057b3e7", "15/9-19 BT2"]
        ]
        for parts in (blocks, response["answer"]["content"]):
            assert any(
                "FREED STUCK PIPE" in x["text"].upper()
                and any(
                    "FREED STUCK PIPE" in a["text"].upper()
                    for a in x.get("annotations", [])
                    if a["type"] == "cortex_search_citation"
                )
                for x in parts
                if x["type"] == "text"
            )
        assert len(refs) == 2 and all(
            c["location"] == "page 1" and c["doc"] == "30196d093057b3e7" for c in refs
        )
    if timing["job"]["case"] == "OG050":
        (route,) = [
            x["tool_result"]
            for x in load(k)["answer"]["content"]
            if x.get("tool_result", {}).get("type") == "agent_router"
        ]
        assert (
            route["content"][0]["json"]["subagent_name"]
            == "OILGAS_GOLD_DEV.AI_R0006.CROSS_DOMAIN_AGENT"
        )
        print("R0006 development misroute retained")


def verify_router(data, tag, late=None):
    from ops.traces import thread_tables
    from ops.trial_agents import agents
    from hashlib import sha256

    t = Target("DEV", "R0006")
    assert data["spec"] == digest(agents(t)["MASTER_ORCHESTRATOR"])
    events = dict(data["events"])
    pinned = data["versions"]
    for name, pin in pinned.items():
        assert data["before"][name]["version"] == data["after"][name]["version"] == pin
        assert data["before"][name]["spec"] == data["after"][name]["spec"]
        if name.endswith("_AGENT"):
            assert data["before"][name]["spec"] == versions["pins"][name]["spec"]
    if late:
        for k, rec in late.items():
            if (
                k in events
                and k != "history"
                and len(rec["rows"]) >= len(events[k]["rows"])
            ):
                events[k] = rec
    complete = set()
    for key, probe in data["probes"].items():
        c = probe.get("case") or data["case"]
        assert cases[c]["split"] == "development"
        reply = load(key)
        assert (
            digest(reply) == probe["response"]
            and reply["query"] == probe["query"]
            and reply["role"] == "OILGAS_DEV_VALIDATOR"
        )
        (route,) = [
            b["tool_result"]
            for b in reply["answer"]["content"]
            if b.get("tool_result", {}).get("type") == "agent_router"
        ]
        sub = route["content"][0]["json"]
        target = sub["subagent_name"].split(".")[-1]
        tables = thread_tables(sub, probe["thread"])
        history = {row["query_id"]: row for row in data["events"]["history"]["rows"]}
        assert history[reply["query"]]["execution_status"] == "SUCCESS"
        for qid, table in tables.items():
            link = history[qid]
            assert (
                link["execution_status"] == "SUCCESS"
                and link["sql_sha"] == sha256(table["sql"].encode()).hexdigest()
                and link["role_name"] == reply["role"]
            )
            rs = table["result_set"]
            assert link["rows_produced"] == len(rs["data"])
            names = [col["name"] for col in rs["resultSetMetaData"]["rowType"]]
            rows = [dict(zip(names, row, strict=True)) for row in rs["data"]]
            if c == "OG050":
                assert len(tables) == 1 and equivalent(
                    truth["water"][1],
                    [
                        [
                            r["WELLBORE_NORM"],
                            float(r["PERIOD_WATER_CUT"])
                            if r["PERIOD_WATER_CUT"] is not None
                            else None,
                        ]
                        for r in rows
                    ],
                )
        try:
            proof = route_proof(t, reply, events, pinned, thread=probe["thread"])
        except (KeyError, ValueError, PermissionError):
            print(tag, key, c, "missing complete event chain", target)
        else:
            assert proof["child"] == target
            print(
                tag,
                key,
                c,
                target,
                "matches",
                target.removesuffix("_AGENT") in cases[c]["routes"],
                "verified SQL",
                len(proof["queries"]),
            )
            if target.removesuffix("_AGENT") in cases[c]["routes"]:
                complete.add(key)
    return complete


route_j = load("route15j-evidence")
assert (
    digest(route_j)
    == "0630cb14675462448ba1450cc1c39c7791ea4b2d54fc05f6db486b1f270c3241"
    and route_j["removed"]
)
assert len(route_j["probes"]) == 2 and verify_router(route_j, "routing check") == {
    "route15j0"
}

k6 = load("route15k-evidence")
late = load("late15k")
assert digest(k6) == "01e48796aaa3ae5cbc1638573dd2269377a393c87769a7d3a10bb85c82cfbf6c"
assert (
    digest(late) == "5795fb6a250f31cb75a8e486c63041b6a84d5ee9c7e763f5e37b85793c44b28b"
    and late["old_and_new"]
)
new_cfg = load("candidate", ROOT / "reports/runtime/actions15j-expected")
assert (
    digest(new_cfg) == k6["artifact"]
    and new_cfg["commit"] == k6["commit"]
    and digest(k6["commit"])
    == "3493a407f1e25859e0480138d40a66cbbbb60b8742e2e4b780eb0f74af1c3f18"
)
assert [f for f in cfg["inputs"] if cfg["inputs"][f] != new_cfg["inputs"][f]] == [
    "ai/ci/render.py"
]
assert len(k6["prior"]) == len(k6["recheck"]) == len(late["pins"]) == 9
for n, pin in late["pins"].items():
    assert (
        pin["version"]
        == k6["recheck"][n]["version"]
        == ("VERSION$4" if n == "MASTER_ORCHESTRATOR" else "VERSION$3")
    )
    assert pin["spec"] == k6["recheck"][n]["spec"]
    assert (pin["spec"] != k6["prior"][n]["spec"]) == (n == "MASTER_ORCHESTRATOR")
assert verify_router(k6, "master v4", late["events"]) == {"route15k0", "route15k1"}
for key, rec in k6["probes"].items():
    parts = rec["thread"]["sql"]["messages"][0]["message_payload"]["content"]
    (statement,) = [
        b["tool_result"]
        for b in parts
        if b.get("tool_result", {}).get("name") == "system_execute_sql"
    ]
    rs = statement["content"][0]["json"]["result_set"]
    (row,) = rs["data"]
    row = dict(
        zip([x["name"] for x in rs["resultSetMetaData"]["rowType"]], row, strict=True)
    )
    if rec["case"] == "OG018":
        assert (
            row["HFTS_WELL_ID"] == "B3H"
            and row["MATCH_STATUS"] == "INSUFFICIENT_EVIDENCE"
            and row["JOB_PROXY_GAL"] is None
            and row["MAPPED_STAGES_VALUE"] is None
        )
    elif rec["case"] == "OG008":
        assert (
            row["STATE_NAME"] == "New Mexico"
            and row["PRODUCED_RECORD_SHARE"] == "0.610656"
        )
        assert not equivalent(
            truth["sources"][1], [[float(row["PRODUCED_RECORD_SHARE"])]]
        )
        print("SV08 fixed point precision failure retained")
    else:
        raise ValueError("scope")


def precision_check(tag):
    from hashlib import sha256

    ev = load(tag)
    answer = load(tag + "0")
    assert (
        digest(answer) == ev["answer"]
        and answer["version"] == ev["pins"]["FRACFOCUS_AGENT"] == "VERSION$3"
    )
    assert (
        answer["role"] == "OILGAS_DEV_VALIDATOR"
        and answer["answer"]["status"] == "completed"
    )
    assert (
        ev["before"]["FRACFOCUS_AGENT"]["spec"]
        == ev["after"]["FRACFOCUS_AGENT"]["spec"]
        == versions["pins"]["FRACFOCUS_AGENT"]["spec"]
    )
    history = {q["query_id"]: q for q in ev["history"]}
    assert history[answer["query"]]["execution_status"] == "SUCCESS"
    tools = [
        x["tool_result"]
        for x in answer["answer"]["content"]
        if x["type"] == "tool_result"
    ]
    assert [x["name"] for x in tools] == ["fracfocus_sv08", "system_execute_sql"]
    assert all(x["status"] == "success" for x in tools)
    sql = tools[-1]["content"][0]["json"]
    h = history[sql["query_id"]]
    rs = sql["result_set"]
    assert (
        h["role_name"] == answer["role"]
        and h["warehouse_name"] == "OILGAS_DEV_QUERY_WH"
        and h["execution_status"] == "SUCCESS"
    )
    assert h["sql_sha"] == sha256(sql["sql"].encode()).hexdigest()
    assert (
        sql["query_id"] == rs["statementHandle"]
        and h["rows_produced"]
        == rs["resultSetMetaData"]["numRows"]
        == len(rs["data"])
        == 1
    )
    row = dict(
        zip(
            [f["name"] for f in rs["resultSetMetaData"]["rowType"]],
            rs["data"][0],
            strict=True,
        )
    )
    assert equivalent(truth["sources"][1], [[float(row["PRODUCED_RECORD_SHARE"])]])
    print(tag, "SV08 typed row bound to executed SQL and independent reference")


cfg_l = load("candidate", ROOT / "reports/runtime/actions15l-expected")
assert (
    digest(cfg_l) == "5daea9cd3c4623a2e6d4bc44d9f744ba1e4e1905212316fdd03ab7c5cd48177c"
)
sv08 = "dbt/models/semantic/fracfocus/frac_water_source_sv.sql"
assert {n for n in cfg_l["inputs"] if cfg_l["inputs"][n] != new_cfg["inputs"][n]} == {
    sv08
}
assert {
    n for n in cfg_l["rendered"] if cfg_l["rendered"][n] != new_cfg["rendered"][n]
} == {"snapshot.sql"}
model = load("precision15l")
assert (
    digest(model) == "389292e8afc56d42659a10b8b58bf4cdf1601f501a96d39bdcf7ac60594eb1d7"
)
assert model["original"] == new_cfg["inputs"][sv08] and model["updated"] == cfg_l[
    "inputs"
][sv08] == sha(ROOT / sv08)
assert (
    model["groups"] == 19
    and model["check"] == 25950
    and equivalent(
        truth["sources"][1], [[float(model["sample"]["produced_record_share"])]]
    )
)
build = load("run_results", ROOT / "reports/runtime/precision15l")
(result,) = build["results"]
assert result["status"] == "success" and result["unique_id"].endswith(
    ".frac_water_source_sv"
)
assert (
    digest(load("precision15m"))
    == "0abe0f5e3475401378340bedf6ddb51eb426cd902b2466a4af0d878c57fd4b84"
)
precision_check("precision15m")

assert (
    digest(load("precision15n"))
    == "1c423bdaf636dc55cd7770c640a8d90b5e458a4418c566c8eaf2a941d6bc7e4c"
)
precision_check("precision15n")
assert load("precision15m0")["query"] != load("precision15n0")["query"]


def equipment_check():
    from hashlib import sha256

    ev = load("equipment15n")
    reply = load("equipment15n0")
    assert (
        digest(ev) == "ce03308012889c9274504a72cbed3a93d986dfe3b60a3b27531abc57d09728e1"
    )
    assert (
        reply["name"] == "CROSS_DOMAIN_AGENT"
        and digest(reply) == ev["answer"]
        and reply["version"] == "VERSION$3"
    )
    assert (
        reply["role"] == "OILGAS_DEV_VALIDATOR"
        and reply["answer"]["status"] == "completed"
    )
    hist = {x["query_id"]: x for x in ev["history"]}
    assert hist[reply["query"]]["execution_status"] == "SUCCESS"
    assert (
        ev["before"][reply["name"]]["spec"]
        == ev["after"][reply["name"]]["spec"]
        == versions["pins"][reply["name"]]["spec"]
    )
    results = [
        b["tool_result"]
        for b in reply["answer"]["content"]
        if b["type"] == "tool_result"
    ]
    assert all(tr["status"] == "success" for tr in results)
    tables = []
    for tr in results:
        if tr["name"] != "system_execute_sql":
            continue
        val = tr["content"][0]["json"]
        q = hist[val["query_id"]]
        table = val["result_set"]
        assert (
            q["role_name"] == reply["role"]
            and q["execution_status"] == "SUCCESS"
            and q["warehouse_name"] == "OILGAS_DEV_QUERY_WH"
        )
        assert (
            q["sql_sha"] == sha256(val["sql"].encode()).hexdigest()
            and val["query_id"] == table["statementHandle"]
        )
        assert (
            q["rows_produced"]
            == table["resultSetMetaData"]["numRows"]
            == len(table["data"])
        )
        tables.append(table["data"])
    assert [len(x) for x in tables] == [41, 15]
    assert equivalent(truth["failures"][1], [[x[0], int(x[1])] for x in tables[0]])
    assert all(
        row == next(full[:3] for full in tables[0] if full[0] == row[0])
        for row in tables[1]
    )
    print(
        "Fresh equipment SQL bound to both result sets. 41 groups agree. No grade for causal support."
    )


equipment_check()
