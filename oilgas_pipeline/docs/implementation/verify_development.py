"""Verify recorded live DEV receipts separately from protected release scoring."""

from pathlib import Path
import sys
import json
from hashlib import sha256

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from docs.implementation.score_primary import load, truth, equivalent, RUN  # noqa: E402
from ai.release.snapshot import digest, sha  # noqa: E402
from ai.release.inventory import inventory  # noqa: E402

assert __debug__
for k, ref in [
    ("svagent15g2", "gap"),
    ("svagent15h0", "suppliers"),
    ("svagent15h1", "mass"),
]:
    r = load(k)
    batch = load(k[:-1] + "-evidence")
    assert (
        batch["before"][r["name"]]["version"]
        == batch["after"][r["name"]]["version"]
        == r["version"]
    )
    assert batch["before"][r["name"]]["spec"] == batch["after"][r["name"]]["spec"]
    h = {a["query_id"]: a for a in batch["history"]["rows"]}
    assert h[r["query"]]["execution_status"] == "SUCCESS"
    for blk in r["answer"]["content"]:
        tr = blk.get("tool_result", {})
        if tr:
            assert tr["status"] == "success"
        if tr.get("name") == "system_execute_sql":
            v = tr["content"][0]["json"]
            rs = v["result_set"]
            q = h[v["query_id"]]
            assert (
                q["execution_status"] == "SUCCESS"
                and q["role_name"] == "OILGAS_DEV_VALIDATOR"
                and q["sql_sha"] == sha256(v["sql"].encode()).hexdigest()
            )
            assert (
                q["rows_produced"]
                == len(rs["data"])
                == rs["resultSetMetaData"]["numRows"]
                and rs["statementHandle"] == v["query_id"]
            )
            rows = [
                [x[1], float(x[0])]
                if ref == "gap"
                else [int(x[0])]
                if ref == "suppliers"
                else [x[0], float(x[1]) if x[1] is not None else None]
                for x in rs["data"]
            ]
            print(ref, len(rows), equivalent(truth[ref][1], rows))
            assert equivalent(truth[ref][1], rows)
base = RUN / "clean-deploy-15g"
cfg = load("candidate", base)
deployment = load("deployment", base)
graph = load("graph", base)
assert (
    digest(deployment)
    == "688be389980891f62e7c93ff4155600110c6cfb830bac89852238721d2783a3b"
)
assert (
    graph["release"] == "R0004"
    and graph["environment"] == "DEV"
    and digest(graph) == deployment["closure"]
)
assert graph["build"] == digest(inventory(RUN / "cleanbuild15g", "dev", "R0004"))
assert (
    graph["commit"] == cfg["commit"]
    and digest(cfg["commit"])
    == "2b9a4ed548146af2c7f96dd65fa5c007d02286729480fcee37504af33f8ba60a"
)
assert len(cfg["inputs"]) == 159 and len(cfg["rendered"]) == 32
for rel, h in cfg["rendered"].items():
    assert sha(base / "rendered" / rel) == h
for f in (base, RUN / "clean-full-15g"):
    entries = list(map(json.loads, (f / "attempt.jsonl").read_bytes().splitlines()))
    assert entries and all(
        r["query_id"] and r["status"] == "OK" and r["release"] == "R0004"
        for r in entries
    )
    assert len(set(x["query_id"] for x in entries)) == len(entries)
assert (
    len(deployment["documents"]) == 7
    and len(deployment["examples"]) == 18
    and deployment["managed"]
)
assert len(deployment["pins"]) == 9 and set(deployment["pins"].values()) == {
    "VERSION$3"
}
assert (
    len(graph["order"]) == 238 and sum(map(len, graph["dependencies"].values())) == 461
)
print(
    "R0004 closure, nine pins, 18 examples, seven original searches and managed MCP DDL verified"
)
ids = {
    x["query_id"]
    for p in RUN.glob("queries-*.jsonl")
    for x in map(json.loads, p.read_bytes().splitlines())
    if x["code"] == "OK"
}
for key, check in (
    ("dag15gd", "ebf0db031bb512577874b402846368a3a1c3478f8896e909e9bec88b711d88c1"),
    ("dag15ge", "df247fcb710a8839c14fef0fd6560411caca04c0eb6646777b12d73b441d5e59"),
):
    data = load(key)
    assert digest(data) == check and digest(cfg) == data["candidate"]
    result = data["result"]
    assert (
        data["manifest"]["role"] == "OILGAS_DEV_VALIDATOR"
        and digest(data["manifest"]) == result["manifest"]
    )
    assert result["status"] == "OK" and result["calls"] == len(result["trace"]) == 2
    assert (
        result["plans"] == [data["receipts"]["plan0"]["plan"]]
        and data["receipts"]["plan0"]["query"] in ids
    )
    for call in result["trace"]:
        rec = data["receipts"][call["sub"]]
        assert (
            rec["agent"] == call["agent"]
            and rec["query"] in ids
            and rec["endpoint"].endswith(
                call["agent"] + "!" + deployment["pins"][call["agent"]]
            )
        )
        assert all(item[1:] == ["success", False] for item in rec["tools"])
        if call["agent"] == "DOCUMENTS_AGENT":
            assert {rec[n] for n in ("attribution", "original", "search")} <= ids
            (c,) = result["evidence"][call["agent"]]["citations"]
            assert (
                c["document"] == "30196d093057b3e7"
                and c["page"] == 1
                and c["quotation"].upper() == "FREED STUCK PIPE"
            )
            assert result["evidence"]["VOLVE_AGENT"]["value"] == 3
        else:
            (st,) = rec["queries"]
            assert (
                rec["reference"] in ids
                and st["history"] in ids
                and st["query"] == call["query"]
            )
            assert (
                len({rec["reference"], rec["query"], st["history"], st["query"]}) == 4
            )
    if key == "dag15gd":
        assert data["bridge"]["query"] in ids and data["bridge"]["confirmation"] in ids
        assert result["synthesis"]["estimate"] == 16417038 / 30
    print(key, "two validated specialist responses")
route = load("failedroute15g")
assert (
    digest(route) == "fe5360b554acf76b51faccb1b1215fe1e0af207eaea56357ea4d383020b52cc5"
)
assert len(route["wrong"]) == 4 and all(
    route[x][1] == -20001 for x in ("PREPARE", "COMMIT", "ABORT", "ROLLBACK")
)
assert all(v[0] == route["after"][k][0] for k, v in route["before"].items())
print("Eight protected gate denials with no state change")
