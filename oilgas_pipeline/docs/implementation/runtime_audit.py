"""Verify the retained trial evidence without any network calls or inference."""

import json
from decimal import Decimal
from pathlib import Path
import hashlib
from collections import Counter

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "reports/runtime"


def load(name):
    return json.loads((OUT / (name + ".json")).read_bytes())


def review():
    summary = load("closeout01")
    assert summary["roles"] == 15 and summary["git"] == 1
    assert len(summary["services"]) == 9 and all(
        disabled == "true" and rsa == "false"
        for _, disabled, rsa in summary["services"]
    )
    assert len(summary["search"]) == 4 and all(
        x[1:] == ["SUSPENDED", "SUSPENDED"] for x in summary["search"]
    )
    assert len(summary["warehouses"]) == 4 and all(
        x[1:] == ["SUSPENDED", "false"] for x in summary["warehouses"]
    )
    assert sum(summary["reserved"].values()) <= 4000
    assert len(summary["DEV"]["agents"]) == 17 and len(summary["PROD"]["agents"]) == 3
    assert len(summary["PROD"]["semantic views"]) == 18
    for name, expected in [("build01", 139), ("retrieval01", 9), ("prodbuild01", 157)]:
        results = load(name + "/run_results")["results"]
        assert len(results) == expected and all(
            x["status"] in ("success", "pass") for x in results
        )
        print(name, Counter(x["status"] for x in results))
    assert [
        x["unique_id"]
        for x in load("semantic01/run_results")["results"]
        if x["status"] == "error"
    ] == ["model.oilgas.frac_ingredient_sv"]
    assert (
        hashlib.sha256((OUT / "prodinventory01.json").read_bytes()).hexdigest()
        == "3b591f5411bf4ee063c927fd8a00d7bc14e2e5e4686ce6556ef6be9d99d6b2f1"
    )
    assert len(load("prodinventory01")["nodes"]) == 190
    v = load("validation01")
    assert len(v) == 21 and all(row[2] == row[3] for row in v[-3:])
    assert all(
        len({x[1] for x in load("toolchecks01")[key]}) == 1 for key in ("SV01", "SV06")
    )
    assert len(load("devfull01")) == 10
    claims = []
    for name in ["case01e" + str(i) for i in range(1, 7)] + ["flat01", "set01"]:
        record = load(name)
        ans = record["answer"]
        assert record["question"] == "How much oil did Volve produce during 2015?"
        assert record["role"] == "OILGAS_DEV_CI" and record["version"] == "VERSION$3"
        assert (
            ans["status"] == "completed"
            and ans["metadata"]["orchestration_model"] == "claude-opus-5-5"
        )
        tools = [b["tool_result"] for b in ans["content"] if b["type"] == "tool_result"]
        assert all(x["status"] == "success" for x in tools)
        sql = [
            c["json"]
            for b in tools
            for c in b["content"]
            if "result_set" in c.get("json", {})
        ]
        assert sql and all("OILGAS_GOLD_PROD" not in x["sql"].upper() for x in sql)
        rs = sql[0]["result_set"]
        cols = [x["name"] for x in rs["resultSetMetaData"]["rowType"]]
        rows = [dict(zip(cols, row, strict=True)) for row in rs["data"]]
        if len(rows) == 1:
            total = Decimal(rows[0]["TOTAL_OIL_SM3"])
        elif len(rows) == 12:
            assert {x.get("MONTH_START_DATE", x.get("MTH")) for x in rows} == {
                f"2015-{i:02}-01" for i in range(1, 13)
            }
            total = sum(Decimal(x["OIL_SM3"]) for x in rows)
        else:
            assert len(rows) == 8 and "ROLLUP" in sql[0]["sql"].upper()
            (rollup,) = [x for x in rows if x["WELLBORE_NORM"] is None]
            total = Decimal(rollup["OIL_SM3"])
        assert abs(total - Decimal("861749.06")) < Decimal("0.00001")
        tokens = ans["metadata"]["usage"]["tokens_consumed"]
        counts = [
            sum(x[k]["total"] for x in tokens)
            for k in ["input_tokens", "output_tokens"]
        ]
        claims.append(
            [
                name,
                round(record["elapsed"], 2),
                *counts,
                len(sql),
                sum(x["name"] == "volve_knowledge" for x in tools),
                record["query"],
            ]
        )
    assert [r[5] for r in claims[:6]] == [0, 0, 0, 0, 0, 1]
    result = load("rest04call")["result"]
    assert (
        not result["isError"]
        and json.loads(result["content"][0]["text"])["status"] == "completed"
    )
    assert load("prodrouter01")["answer"]["status"] == "completed"
    # The original nested router failure must remain visible, even though its transport succeeded.
    assert "suspended" in json.dumps(load("router01")["answer"]["content"]).lower()
    rag = load("rag02")["answer"]
    title = next(
        b["tool_result"]["content"][0]["json"]["search_results"][0]["doc_title"]
        for b in rag["content"]
        if b["type"] == "tool_result"
    )
    assert "depth-v1 | paragraph 1" in title
    assert "975d37574f670d2b" in "".join(
        x["text"] for x in rag["content"] if x["type"] == "text"
    )
    print(
        "Fail closed on chunk/document mismatch. No verified PROD serving or rollback."
    )
    return claims


if __name__ == "__main__":
    for row in review():
        print(*row, sep="|")
