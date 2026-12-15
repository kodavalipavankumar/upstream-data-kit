"""Audit saved data, dependency closure and negative evidence. No account or network access."""

from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
import duckdb  # noqa: E402
from ai.ci.semantic import Target  # noqa: E402
from ai.ci.render import read  # noqa: E402
from ai.evals.evaluate import equivalent  # noqa: E402
from ai.evals.runtime import catalog, reference_sql, matrix  # noqa: E402
from ai.knowledge.citations import check  # noqa: E402
from ai.knowledge.catalog import Resolver  # noqa: E402
from ai.mcp.contracts import ask_managed  # noqa: E402
from ai.release.closure import CORE, ROOT_AGENT, resolve, validate_observed  # noqa: E402
from ai.release.inventory import inventory  # noqa: E402
from ai.release.package import package  # noqa: E402
from ai.release.snapshot import digest, sha, OUTPUT  # noqa: E402
from ops.observe import parse_agent  # noqa: E402
from ops.corpus import NOTES  # noqa: E402
from audit import require  # noqa: E402

RUN = ROOT / "reports/runtime"


def load(name):
    return json.loads((RUN / (name + ".json")).read_bytes())


def mutation_controls(preview):
    """Synthetic changes only. No transfer to the serving registry."""
    from copy import deepcopy

    g = dict(preview, commit="e" * 40, build="f" * 64)
    t = Target("PROD", g["release"])
    versions = {k: "VERSION$3" for k in g["agents"]}
    expected = dict(
        ddl={k: h for k, h in g["definitions"].items() if k.endswith("_SV")},
        documents=["d" * 64],
        grants=["fixture"],
        stage=["fixture"],
        policies=["fixture"],
        model="fixture",
        bindings=["fixture"],
        versions=versions,
    )
    obs = dict(
        expected,
        graph=digest(g),
        build=g["build"],
        definitions=g["definitions"],
        dependencies=g["dependencies"],
        versions={
            agent: dict(
                version=ver, default=ver, spec=g["definitions"][t.ai + "." + agent]
            )
            for agent, ver in versions.items()
        },
        search={
            k: dict(corpus=g["corpus"], ready=True, query_id="fixture")
            for k in g["definitions"]
            if k.endswith("_DOC_SEARCH")
        },
    )
    require(validate_observed(g, obs, expected), "positive fixture")
    checks = 0
    for field, key in (
        [
            (k, None)
            for k in (
                "model",
                "grants",
                "policies",
                "bindings",
                "stage",
                "documents",
                "ddl",
                "dependencies",
                "definitions",
            )
        ]
        + [("versions", a) for a in g["agents"]]
        + [("search", s) for s in obs["search"]]
    ):
        changed = deepcopy(obs)
        if key is None:
            changed[field] = {}
        elif field == "versions":
            changed[field][key]["default"] = "LIVE"
        else:
            changed[field][key]["ready"] = False
        try:
            validate_observed(g, changed, expected)
        except ValueError:
            checks += 1
        else:
            raise ValueError("drift accepted " + field)
    print("Synthetic drift checks rejected", checks)


def verification():
    spec = ROOT.parent / "AGENTS_CICD_PLAN.md"
    plan = spec.read_text(encoding="utf8").split("## Implementation record")[0].rstrip()
    original = Path(
        os.environ.get(
            "OILGAS_V3_SPEC",
            ROOT.parent / "Snowflake_OilGas_Multi_Agent_Master_Plan_V3 (2).md",
        )
    )
    require(
        sha(original)
        == "1886e045f54d465541ba20434150f8b647be9e69e2794f064a789541ff6d231f"
        and plan == original.read_text(encoding="utf8").rstrip(),
        "V3 mismatch",
    )
    ledger = [
        r.split("|")
        for r in (HERE / "REQUIREMENTS_TRACEABILITY.md")
        .read_text(encoding="utf8")
        .splitlines()[8:]
        if r
    ]
    require(
        len(ledger) == 249
        and all(len(row) == 14 and all(v.strip() for v in row) for row in ledger),
        "ledger",
    )
    print("V3 matches original", Counter(r[2] for r in ledger))
    for category in ("mandatory", "conditional", "optional"):
        print(category, Counter(r[8] for r in ledger if r[2] == category))
    cases, suites = catalog()
    jobs = list(matrix())
    from ai.evals.runtime import validate_matrix

    validate_matrix(jobs)
    require(len(set(map(digest, jobs))) == len(jobs) == 148, "matrix")
    require({j["case"] for j in matrix(release=True)} == set(cases), "release coverage")
    print(
        "Holdout", len(suites["holdout"]), "offline job count", len(jobs), digest(jobs)
    )
    t = Target("PROD", "R0002")
    path = ROOT / "dbt/target/check_prod_R0002/manifest.json"
    files, m = package(t, "a" * 64, "2026-12-14", thin=False, corpus="b" * 64)
    graph = resolve(files, m, json.loads(path.read_bytes()))
    mutation_controls(graph)
    print("Preview, synthetic input IDs", len(graph["order"]), digest(graph))
    print(
        "Service graph",
        len([k for k in graph["order"] if k.endswith("_DOC_SEARCH")]),
        "skills",
        len([k for k in graph["order"] if k.startswith("skill/")]),
    )
    old = load("prodinventory01")
    actual = inventory(RUN / "prodbuild01", "prod", "R0001")
    require(
        actual["nodes"] == old["nodes"] and actual["vars"]["enable_corpus"] is False,
        "PROD receipts",
    )
    print(
        "Missing PROD R0001 agents",
        sorted((CORE | {ROOT_AGENT}) - old["agents"].keys()),
    )
    print(
        "Authorized terms",
        [(env, len(Resolver(Target(env, "R0002")).terms)) for env in ("DEV", "PROD")],
    )
    results = ROOT / "dbt/target/audit_tests/run_results.json"
    require(
        sha(results) in (HERE / "TEST_EXECUTION_REPORT.md").read_text(encoding="utf8"),
        "local result digest",
    )
    runs = json.loads(results.read_bytes())["results"]
    require(
        len(runs) == 87 and all(r["status"] == "pass" for r in runs), "local data tests"
    )
    registry = read("evals/ground_truth.yaml")
    with duckdb.connect(str(OUTPUT / "state/v3_final.duckdb"), read_only=True) as db:
        for code, (unit, sql) in reference_sql(t).items():
            query = sql.replace(t.schema("MART"), "mart")
            require(
                unit == registry[code][2]
                and equivalent(
                    db.sql(registry[code][4]).fetchall(), db.sql(query).fetchall()
                ),
                code,
            )
    print("Local parity for translated reference SQL", len(registry))

    class Saved:
        target = Target("DEV", "R0001")

        def post(self, path, body):
            return load(
                "rest04list" if body["method"] == "tools/list" else "rest04call"
            )

    tools = load("rest04list")["result"]["tools"]
    require(
        ask_managed(Saved(), digest(tools), "How much oil did Volve produce in 2015?"),
        "MCP read",
    )
    print("Retained managed MCP result decoded")
    for name, env in [("router01", "DEV"), ("prodrouter01", "PROD")]:
        obj = load(name)
        try:
            parse_agent(
                obj["answer"],
                target=Target(env, "R0001"),
                role=obj["role"],
                request=obj["query"],
                allowed={"agent_router": "agent_router"},
                verify_query=lambda _: None,
            )
        except ValueError as error:
            require(str(error) == "unverified routed call", name)
            print(name, "NOT_EVALUATED", error)
        else:
            raise ValueError("router without child proof passed")
    rag = load("rag02")["answer"]
    note = NOTES["depth"][2]
    key = digest(["depth", note])
    (doc,) = [r for r in load("DEVR0001-corpus") if r["doc"] == "depth"]
    require(sha256(note.encode()).hexdigest() == doc["content_hash"], "depth bytes")
    row = dict(
        doc_id=doc["doc"],
        revision_id=doc["revision"],
        scope_name=doc["scope"],
        content_hash=doc["content_hash"],
        title=doc["title"],
        location="paragraph 1",
        chunk_index=0,
        chunk_id=key,
        chunk_text=note,
        status="APPROVED",
        release_id="R0001",
    )
    annotations = [
        a
        for block in rag["content"]
        for a in block.get("annotations", [])
        if a["type"] == "cortex_search_citation"
    ]
    require(
        annotations
        and any(a["doc_id"] == key and a["doc_id"] != doc["doc"] for a in annotations),
        "recorded identity error",
    )
    try:
        check(
            rag,
            [row],
            lambda r: note.encode(),
            release="R0001",
            scopes={"knowledge"},
            revoked=set(),
            support={(key, note)},
        )
    except ValueError as error:
        print("Historic K8 defect reproduced", error)
    else:
        raise ValueError("misidentified citation accepted")
    live = load("k8answer15")
    proof = load("k8proof15")
    require(
        proof["answer"] == live["query"] and len(proof["queries"]) == 3,
        "K8 query identity",
    )
    require(proof["agent"][live["name"]]["version"] == live["version"], "K8 version")
    require(
        check(
            live["answer"],
            [proof["source"]],
            lambda _: note.encode(),
            release="R0001",
            scopes={"knowledge"},
            revoked=set(),
            support={(key, note)},
        )
        == [key],
        "K8 actual citation",
    )
    print("Recorded K8 DEV identity verified", live["query"])
    import yaml

    stored = RUN / "release-r0002"
    candidate = json.loads((stored / "candidate.json").read_bytes())
    deployed = json.loads((stored / "deployed.json").read_bytes())
    executed = json.loads((stored / "executed-graph.json").read_bytes())
    require(
        digest(executed) == deployed["closure"]
        and digest(candidate) == deployed["manifest"],
        "R0002 exact identity",
    )
    require(
        executed["build"] == digest(inventory(RUN / "build15", "prod", "R0002")),
        "R0002 executed graph",
    )
    require(
        executed["corpus"] == digest(load("PRODR0002-corpus"))
        and digest(load("owner-R0002"))
        == "23ae4afe4033fb35c6966ad163104b9d17a3a1549bb6107aa6c7a2aa12f0ce4a",
        "owner manifest",
    )
    checks = load("validation15")
    require(
        len(checks["semantic"]) == 14
        and all(
            row["status"] == "PASS"
            and row["gold"]["agrees"]
            and row["semantic"]["agrees"]
            for row in checks["semantic"].values()
        ),
        "R0002 comparisons",
    )
    require(
        len(checks["examples"]) == 18
        and all(row["rows"] > 0 for row in checks["examples"].values()),
        "R0002 semantic examples",
    )
    require(
        set(deployed["versions"])
        == set(checks["versions"])
        == set(executed["agents"])
        == CORE | {ROOT_AGENT},
        "R0002 endpoints",
    )
    for name, version in deployed["versions"].items():
        (actual,) = [
            v
            for v in checks["versions"][name]["rows"]
            if str(v["is_default"]).lower() == "true"
        ]
        rel = f"agents/{name.lower()}/agent_spec.yaml"
        spec = stored / "rendered" / rel
        require(
            sha(spec) == candidate["rendered"][rel]
            and version == actual["name"]
            and yaml.safe_load(actual["agent_spec"])
            == yaml.safe_load(spec.read_bytes()),
            name,
        )
    require(
        checks["terms"]["hash"]
        == "60cbdc20b23037dfa1aaa9259451055eb1562e6a6d6b3078e5a13551c37c3c53",
        "bindings",
    )
    print(
        "Recorded R0002 build, corpus, all seven defaults, 18 examples, 14 independent SQL comparisons verified"
    )
    print("No live results inferred from offline replay")


if __name__ == "__main__":
    verification()
