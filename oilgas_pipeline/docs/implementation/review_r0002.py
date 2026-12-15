"""Replay only the named trial receipts. No simulated scores or release attestation."""

from pathlib import Path
import json
import sys
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ai.ci.semantic import Target  # noqa: E402
from ai.release.snapshot import digest  # noqa: E402
from ai.release.package import verify  # noqa: E402
from ops.measure import compare, tools  # noqa: E402
from ops.validation import context_input  # noqa: E402
from ops.traces import route_proof  # noqa: E402

RUN = ROOT / "reports/runtime"


def load(path):
    return json.loads((RUN / (path + ".json")).read_bytes())


def review():
    assert __debug__
    approved = load("owner-R0002-b")
    assert (
        digest(approved)
        == load("append15c")["hash"]
        == "f01b6bc7d0aa8154876825c4decd566db0c4a79c9de41f426d866cb3a5521abf"
    )
    assert (
        approved["corpus"]
        == load("refresh15j")["membership"]
        == digest(load("DEVR0002-corpus"))
    )
    assert len(approved["terms"]) == 11 and len(approved["decisions"]) == 7

    def bronze(name):
        rows = [json.loads(s) for s in (RUN / name).read_bytes().splitlines()]
        data = {r["name"]: (r["count"], r["hash"]) for r in rows}
        assert len(data) == len(rows) == 66 and len({r["query"] for r in rows}) == 66
        return data

    assert bronze("bronze15p.jsonl") == bronze("verified-bronze15p.jsonl")
    prefix = "release-r0002-c/"
    manifest = load(prefix + "candidate")
    deployed = load(prefix + "deployed")
    stage = load(prefix + "snapshot-proof")
    assert (
        digest(manifest["commit"])
        == "38cb4f1e1cd76e10342075b76e051b47097d35994011c5d79618ed1d5b79681b"
    )
    assert (
        digest(manifest)
        == stage["manifest"]
        == deployed["manifest"]
        == "368e838cf1d6f198d4cbd9302eefa80e25a7056f811fdb8c75a520222c6566bb"
    )
    assert stage["source"]["hash"] == digest(manifest["inputs"]) and stage["rendered"][
        "hash"
    ] == digest(manifest["rendered"])
    verify(RUN / prefix / "rendered", manifest["rendered"])
    graph = load(prefix + "original-build-graph")
    assert (
        digest(graph)
        == "9799657f93c5652b1d8ff707b4425110bda535718be7c54467aca523252e9553"
    )
    assert len(graph["definitions"]) == 236
    physical = load(prefix + "preseal15p-physical")
    assert physical["versions"] == deployed["versions"] and set(
        physical["versions"]
    ) == set(graph["agents"])
    assert set(physical["originals"]) == set(approved["decisions"])
    for x in load("DEVR0002-corpus"):
        h, q = physical["originals"][x["doc"]]
        assert q and x["content_hash"] == h
    assert len(physical["search"]) == 3 and all(
        row["query"] and row["corpus"] == manifest["corpus"] == approved["corpus"]
        for row in physical["search"].values()
    )
    print(
        "Two Bronze inventories, stage, original files, pins, indexed memberships verified. Physical custody not inferred."
    )
    sql = load("augment15a-report")
    hits = sql["report"]
    assert sql["sql"] and hits["query"]
    report, well, doc = sql["matched"][0]
    filters = {
        k: v for x in hits["request"]["filter"]["@and"] for k, v in x["@eq"].items()
    }
    assert filters == dict(DOC_ID=doc, DDR_REPORT_ID=report, WELL_KEY=well)
    assert any(
        r["DOC_ID"] == doc
        and "FREED STUCK PIPE" in r["CHUNK_TEXT"].upper()
        and int(r["PAGE_NUMBER"]) == 1
        and r["CONTENT_HASH"] == physical["originals"][doc][0]
        for r in hits["results"]
    )
    req = load("augment15a-request")
    prompt = req["request"]["messages"][0]["content"][0]["text"]
    assert (
        context_input(req["packet"], prompt)
        and req["search"]["results"][0]["CHUNK_TEXT"] in prompt
    )
    ans = load("augment15a-response")
    result = load("augment15b-results")
    assert digest(req) == result["request"] and digest(ans) == result["response"]
    (stmt,) = [x["statement"] for x in ans["message"]["content"] if x["type"] == "sql"]
    assert digest(stmt) == result["statement"] and result["categories"] == [
        ["waiting on weather"]
    ]
    assert result["result"] == result["reference"] == [[1925.5]]
    live = load("mcplive15w_agent")
    success = {
        b["tool_result"]["name"]
        for b in live["answer"]["content"]
        if b["type"] == "tool_result" and b["tool_result"]["status"] == "success"
    }
    assert success == {"dev_training_get_reference", "dev_training_lookup_glossary"}
    assert (
        live["role"] == "OILGAS_DEV_VALIDATOR"
        and digest(live["query"])
        == "0ac6200e6b0cb618194757065db134a7306828462d5493d1f7b3a10e33f69d54"
    )
    worker = (RUN / "worker-controls15.txt").read_text(encoding="utf-8-sig")
    assert all(
        k + ": true" in worker
        for k in (
            "denial",
            "invalidArguments",
            "unlistedDenied",
            "clientDeadline",
            "expiry",
            "revocation",
        )
    )
    session = load("thread15o")
    assert (
        session["OG036"]["parent"] == session["OG009"]["reply"]
        and session["OG009"]["reply"]
    )
    assert (
        session["owner"] == session["cleanup"] == 200
        and session["foreign"] == 404
        and not session["leaked"]
        and session["count"] == 4
    )
    roles = load("personas15i")
    assert len({p["identity"][2] for p in roles.values()}) == 3
    for k, p in roles.items():
        assert p["identity"][:2] == ["OILGAS_" + k + "_SVC", "OILGAS_" + k]
        assert p["agent"]["code"] == "399513" and not p["agent"]["content"]
        assert (
            p["originals"]["code"] == 2003
            and p["foreign"]["code"] == 2043
            and p["completions"]["code"] == 399118
        )
        assert (
            p["operations"]["hits"] == 1
            if k == "DOCS_ONLY"
            else p["operations"]["code"] == 399118
        )
        assert (
            p["production"]["n"] == 526
            if k == "STRUCTURED_ONLY"
            else p["production"]["code"] == 2003
        )
    print(
        "SQL and Search directions, hosted MCP, restricted roles and 4-message isolation passed for the observed scopes."
    )
    template = load("include15s")
    assert template["dry"][1] == digest(
        "select 'R0002' as candidate, 7 as sample_count;"
    )
    assert template["execute"][1] == template["direct"][1] == [["R0002", 7]]
    lookup = load("v2report15a")
    assert (
        lookup["30196d093057b3e7"]["rows"] == lookup["15_9_19_BT2_1998_01_11"]["rows"]
    )
    assert (
        lookup["30196d093057b3e7"]["status"] == "OK"
        and lookup[""]["status"] == "INVALID"
    )
    assert all(
        lookup[x]["status"] == "NO_DATA"
        for x in ("unknown", "37", "30196d093057b3e7-v1")
    )
    delivery = load("labresults15d-final")
    assert len(delivery) == 3
    for path, data in delivery.items():
        assert all(data["before"][k][:2] == v[:2] for k, v in data["after"].items())
        for k in ("VOLVE_PRODUCTION_MONTHLY_SV", "FRAC_JOB_SV"):
            assert data[k][:2] == load("manual15b")[k][:2]
        calls = [load(k) for k in data if k.startswith("labresults15d-")]
        assert len(calls) == 4
        for c in calls:
            assert (
                c["role"] == "OILGAS_DEV_VALIDATOR"
                and c["version"] == "VERSION$2"
                and c["answer"]["status"] == "completed"
            )
        print(path, "median seconds", median(c["elapsed"] for c in calls))
    records = compare(
        "matched15k",
        "held15n",
        archived_inputs=json.loads(
            Path(__file__).with_name("legacy_development_inputs.json").read_bytes()
        ),
    )
    assert (
        records == load("matched-results15")
        and records["metrics"]["assignments"] == 104
    )
    print(
        "Matched DEV receipts",
        records["metrics"]["attempts"],
        "routed proofs",
        records["metrics"]["verified_routes"],
    )
    summarize(prefix, "preseal15p", deployed)
    latest = "release-r0002-d/"
    corrected = load(latest + "candidate")
    staged = load(latest + "snapshot-proof")
    fixed = load(latest + "deployed")
    revised = load(latest + "original-build-graph")
    assert (
        digest(corrected)
        == staged["manifest"]
        == fixed["manifest"]
        == "e511e6092f340fd1e86905b47cb61c058142c5a00087dd295ca854647b89c53b"
    )
    assert (
        digest(revised)
        == "9f59e5aea773478ba9f2db6a2960e4b61d64deb5f758c1603b431b5e23fb02d1"
    )
    assert (
        digest(corrected["commit"])
        == "938593250821c24382f8b9d07d0be77bafdad50f97f210393ac9332d52d94e0e"
    )
    assert (
        digest(corrected["inputs"]) == staged["source"]["hash"]
        and digest(corrected["rendered"]) == staged["rendered"]["hash"]
    )
    verify(RUN / latest / "rendered", corrected["rendered"])
    assert len(fixed["versions"]) == 7 and set(fixed["versions"]) == set(
        revised["agents"]
    )
    assert set(revised["definitions"]) - set(graph["definitions"]) == {
        "OILGAS_GOLD_PROD.AI_R0002.GET_REPORT_EVIDENCE_V2"
    }
    assert all(
        v == manifest["inputs"][k]
        for k, v in corrected["inputs"].items()
        if k.startswith("dbt/")
    )
    actual = load(latest + "preseal15w-physical")
    assert (
        set(actual["originals"]) == set(physical["originals"])
        and len(actual["search"]) == 3
    )
    assert all(
        v[0] == physical["originals"][k][0] for k, v in actual["originals"].items()
    )
    assert actual["bindings"]["hash"] == physical["bindings"]["hash"]
    assert set(actual["v2"]) == set(lookup) - {"ddl", "create"}
    for k, results in actual["v2"].items():
        assert results["query"] and all(
            results[field] == lookup[k][field] for field in ("rows", "status")
        )
    summarize(latest, "preseal15w", fixed)
    endpoint = "release-r0002-e/"
    candidate = load(endpoint + "candidate")
    committed = load(endpoint + "deployed")
    receipt = load(endpoint + "snapshot-proof")
    linked = load(endpoint + "original-build-graph")
    assert (
        digest(candidate)
        == receipt["manifest"]
        == committed["manifest"]
        == "001ddd0bf07c76e374e4affb6201798561b8ee2da66e848c2742d57d53a64834"
    )
    assert (
        digest(linked)
        == "86c1ef3b6f9b0bf662d1c15df56efda1d950e981ef7d57863206b96f72db2d33"
    )
    assert (
        digest(candidate["commit"])
        == "d6bd4774f8c98d8da88b8bf74f3fd743b03a6d880040a02dde70e5dc2860d6c2"
    )
    verify(RUN / endpoint / "rendered", candidate["rendered"])
    assert (
        digest(candidate["inputs"]) == receipt["source"]["hash"]
        and digest(candidate["rendered"]) == receipt["rendered"]["hash"]
    )
    assert {
        k
        for k, v in linked["definitions"].items()
        if revised["definitions"].get(k) != v
    } == {"OILGAS_GOLD_PROD.AI_R0002.CROSS_DOMAIN_AGENT"}
    assert {
        k.split(".")[-1]
        for k, v in linked["closure"].items()
        if revised["closure"].get(k) != v
    } == {"CROSS_DOMAIN_AGENT", "MASTER_ORCHESTRATOR"}
    assert (
        "OILGAS_GOLD_PROD.AI_R0002.VOLVE_EQUIPMENT_FAILURE_SV"
        in linked["dependencies"]["OILGAS_GOLD_PROD.AI_R0002.CROSS_DOMAIN_AGENT"]
    )
    assert (
        set(committed["versions"]) == set(linked["agents"])
        and len(linked["agents"]) == 7
    )
    assert {
        k for k, v in committed["versions"].items() if fixed["versions"].get(k) != v
    } == {"CROSS_DOMAIN_AGENT"}
    current = load(endpoint + "preseal15z-physical")
    assert current["bindings"]["hash"] == actual["bindings"]["hash"] and set(
        current["search"]
    ) == set(actual["search"])
    assert {k: v[0] for k, v in current["originals"].items()} == {
        k: v[0] for k, v in actual["originals"].items()
    }
    assert all(
        v["query"] and v["corpus"] == candidate["corpus"]
        for v in current["search"].values()
    )
    assert all(
        v["query"] and all(v[f] == lookup[k][f] for f in ("status", "rows"))
        for k, v in current["v2"].items()
    )
    summarize(endpoint, "preseal15z", committed)
    continued_trials(candidate, committed)
    native = load("evaluation15x")
    assert native["observations"][-1]["fields"]["status"] == "COMPLETED"
    assert native["config"]["metrics"] == [
        {"name": "answer_correctness", "version": "v3"}
    ]
    (score,) = load("score15y")["records"]
    assert (
        score["eval_agg_score"] == 1
        and json.loads(score["metric_status"])["code"] == 200
        and not score["has_error"]
    )
    assert (
        score["metric_name"] == "answer_correctness"
        and digest(score["request_id"])
        == "d34991831a8a308e741df04a178b0650ef6c33d5ebb9130b194125fd2197b5c5"
    )
    actions = load("actions15z")
    for job in ("49584680593", "49585317008", "49576992128"):
        assert actions[job]["result"] == "success"
        if job != "49576992128":
            assert actions[job]["commit"] == candidate["commit"]
    print("One native development score verified", score["eval_agg_score"])
    print("No sealed primary suite or release authorization inferred.")


def continued_trials(candidate, deployed):
    from ai.ci.semantic import views
    from ops.campaign import TOOLS, SEARCH, FUNCTIONS

    folder = "release-r0002-e/"
    t = Target("PROD", "R0002")
    ddl = load(folder + "readback15")
    expected = {x["name"] for x in views(t).values()}
    expected.update(
        t.ai + "." + x for x in (*TOOLS, *SEARCH, *FUNCTIONS, *deployed["versions"])
    )
    assert len(expected) == 36 and set(ddl["ddl"]) == set(ddl["queries"]) == expected
    assert not ddl["unreadable"] and not ddl["mismatches"]
    for fq, checks in ddl["queries"].items():
        assert set(checks) == {"OILGAS_PROD_DEPLOY", "OILGAS_VALIDATOR"}
        assert {r["hash"] for r in checks.values()} == {ddl["ddl"][fq]}
        assert len({r["query"] for r in checks.values()}) == 2
    assert len(ddl["scans"]) == 8
    for qid, row in ddl["scans"].items():
        (history,) = row["history"]
        assert history["query_id"] == qid and history["execution_status"] == "SUCCESS"
        assert row["error"] == 100071 and row["query"] and "hash" not in row
    print(
        "Compared 36 live object definitions. Result scans rejected for eight SQL IDs."
    )
    negative = load("negative-actions15")
    assert len(negative) == 3 and {row["workflow"] for row in negative.values()} == {
        "sync.yml",
        "compare.yml",
        "release.yml",
    }
    assert all(
        row["result"] == "skipped" and row["jobs"] == [["skipped", 0]]
        for row in negative.values()
    )
    pr = load("pr15")
    receipt = load("pr1dev15/receipt")
    assert pr["closed"] and pr["pr"] == receipt["pr"] == 1 and pr["status"] == "success"
    assert len(pr["refs"]) == 2 and set(pr["refs"].values()) == {"removed"}
    assert (
        pr["head"] == candidate["commit"] == receipt["head"]
        and pr["run"] == receipt["workflow"]
    )
    assert len(pr["steps"]) == 13 and all(step[1] == "success" for step in pr["steps"])
    assert (
        set(receipt["created"])
        == set(receipt["cleanup"])
        == {"OILGAS_SILVER_DEV.VOLVE_PR_1", "OILGAS_GOLD_DEV.MART_PR_1"}
    )
    run = load("pr1dev15/run_results")
    assert (
        run["metadata"]["invocation_id"]
        == receipt["invocation"]
        == load("pr1dev15/manifest")["metadata"]["invocation_id"]
    )
    assert sorted(x["status"] for x in run["results"]) == [
        "pass",
        "pass",
        "success",
        "success",
    ]
    assert receipt["denied"][0] == 2043 and receipt["denied"][1]
    assert (
        receipt["before"]["values"]
        == receipt["isolated"]["values"]
        == receipt["after"]["values"]
    )
    assert receipt["isolated"]["values"][0] == 526
    steward = load("stewardr215")
    detail = load("stewardr215-check")
    assert (
        digest(detail) == steward["answer"]["digest"]
        and detail["version"] == steward["version"]
    )
    (call,) = [
        b["tool_result"]
        for b in detail["answer"]["content"]
        if b["type"] == "tool_result"
    ]
    assert (
        call["name"] == "data_steward_get_data_coverage" and call["status"] == "success"
    )
    data = call["content"][0]["json"]
    result = json.loads(data["result"])
    assert data["query_id"] and result["status"] == "OK" and len(result["rows"]) == 18
    assert (
        digest(sorted(map(digest, result["rows"])))
        == steward["cases"]["Volve"]["rows"]
        == steward["cases"]["volve"]["rows"]
    )
    denied = load("stewardr215-deny")
    assert (
        denied["role"] == detail["role"] == "OILGAS_DEV_VALIDATOR"
        and denied["name"] == "EXTERNAL_TRAINING_AGENT"
    )
    assert (
        denied["query"] == steward["denial"][0]
        and not denied["answer"]["content"]
        and str(denied["answer"]["code"]) == "399513"
    )
    print("PR, cleanup, branch guard, steward and external agent denial verified.")
    skill = load("skills15-summary")
    assert len(skill["stage"]) == 17
    for path, row in skill["stage"].items():
        assert row["sha"] == candidate["inputs"][path] and row["get"] and row["put"]
    events = skill["events"]
    roots = [r for r in events if r["event"] == "Agent"]
    assert [r["version_name"] for r in roots] == ["VERSION$4", "VERSION$4", "VERSION$3"]
    for key, trace in zip(("default", "new", "old"), roots, strict=True):
        name = "production-analysis" if key == "old" else "water-source-analysis"
        r = skill["runs"][key]
        if key == "default":
            answer = r["answer"]
        else:
            record = load("skills15-" + key)
            assert (
                digest(record) == r["hash"]
                and record["query"] == r["query"]
                and record["version"] == trace["version_name"]
            )
            answer = record["answer"]
        assert (
            answer["status"] == "completed"
            and trace["principal"] == "OILGAS_DEV_VALIDATOR_SVC"
        )
        assert trace["version_name"] == skill["versions"][name]["pin"]
        assert any(
            x["trace_id"] == trace["trace_id"]
            and x["event"] == "ServerSkillTool_" + name
            for x in events
        )
        (response,) = [
            x["tool_result"] for x in answer["content"] if x["type"] == "tool_result"
        ]
        assert response["name"] == "server_skill" and response["status"] == "success"
        payload = response["content"][0]["json"]
        text = (
            (ROOT / "ai/skills" / name / "SKILL.md")
            .read_text(encoding="utf8")
            .split("---", 2)[2]
            .strip()
        )
        assert payload["skill_name"] == name and text in payload["content"]
    print("17 staged hashes and three native skill traces verified.")
    fault = load("mcpfault15")
    back = load("mcprecovery15")
    variants = load("worker-drill15")
    assert variants["previous"] == fault["restored"] == back["worker"]
    assert set(variants["versions"]) == {"narrow", "retired"}
    assert len({back["worker"], *(r["id"] for r in variants["versions"].values())}) == 3
    assert back["checks"]["discovery"] and back["checks"]["revocation"]
    for name in ("narrow", "retired", "restored_probe", "recovered"):
        source = back if name == "recovered" else fault[name]
        data = load("mcpback15_agent" if name == "recovered" else "mcpfault15-" + name)
        assert source["query"] == data["query"] and digest(data) == source.get(
            "hash", source.get("sha")
        )
        assert (
            data["role"] == "OILGAS_DEV_VALIDATOR"
            and data["name"] == "EXTERNAL_TRAINING_AGENT"
            and data["version"] == "VERSION$3"
        )
        parts = data["answer"]["content"]
        tools = [p["tool_result"] for p in parts if p["type"] == "tool_result"]
        assert len(tools) == 2
        by_name = {t["name"]: t for t in tools}
        assert set(by_name) == {
            "dev_training_lookup_glossary",
            "dev_training_get_reference",
        }
        for key, value in [
            ("dev_training_lookup_glossary", "True vertical depth"),
            ("dev_training_get_reference", "Measured depth follows the path."),
        ]:
            successful = name == "recovered" or (
                name == "narrow" and key.endswith("glossary")
            )
            r = by_name[key]
            assert r["status"] == ("success" if successful else "error")
            if successful:
                assert value in json.dumps(r["content"])
            else:
                assert value not in json.dumps(parts)
                assert ("Unknown tool" if name == "narrow" else "Gone") in json.dumps(
                    r["content"]
                )
    print(
        "Worker withdrawal, stale service, initial failed retry and recovered tools verified."
    )
    rights = load("roles15b")
    assert rights["bronze"]["owners"] == {"ACCOUNTADMIN": 68}
    assert [x["project_or_nested_grants"] for x in rights["inherited_summary"]] == [0]
    roles = [x for x in rights.values() if isinstance(x, dict) and "effective" in x]
    assert len(roles) == 16 and not any(
        x["effective"]["foreign"]
        or x["future"]["grants"]
        or x["effective"]["bronze_write"]
        for x in roles
    )
    assert rights["OILGAS_PROD_DEPLOY"]["effective"]["r2_own"] == 96
    assert rights["OILGAS_PROD_CONSUMER"]["effective"]["r2"] == 0
    print(
        "Historical pre-transfer baseline only. Run verify_custody.py for the later sealed graph."
    )


def summarize(prefix, op, deployed):
    raw = load(prefix + op + "-observations")
    assert raw["versions"] == deployed["versions"]
    assert set(raw["before"]) == set(raw["after"]) == set(raw["versions"])
    for k, pin in raw["versions"].items():
        assert (
            raw["before"][k]["version"] == raw["after"][k]["version"] == pin
            and raw["before"][k]["spec"] == raw["after"][k]["spec"]
        )
    for case, r in raw["results"].items():
        if "error" in r:
            print(case, "error", r["error"])
            continue
        record = load(op + "-" + case)
        assert digest(record) == r["digest"]
        try:
            verified = route_proof(
                Target("PROD", "R0002"), record, raw["events"], raw["versions"]
            )
            status = verified["child"]
        except (ValueError, KeyError, PermissionError):
            status = "NO COMPLETE PROOF"
        print(case, status, tools(record["answer"]))


if __name__ == "__main__":
    review()
