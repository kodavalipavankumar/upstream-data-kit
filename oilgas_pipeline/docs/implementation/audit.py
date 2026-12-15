"""Read-only evidence reconciliation. Run from oilgas_pipeline after the documented lab."""

from collections import Counter
from pathlib import Path
import json
import re
import sys
from unittest import TestLoader

HERE = Path(__file__).resolve().parent
PIPE = HERE.parents[1]
ROOT = PIPE.parent
sys.path.insert(0, str(PIPE))

from ai.release.package import verify, sources, sha, digest  # noqa: E402
from ai.release.snapshot import OUTPUT  # noqa: E402
from ai.ci.render import read  # noqa: E402
from ai.evals.evaluate import gate  # noqa: E402


def lines(path):
    return path.read_text(encoding="utf8").splitlines()


def require(value, name):
    if not value:
        raise ValueError(name)


def audit():
    ledger = [
        line.split("|")
        for line in lines(HERE / "REQUIREMENTS_TRACEABILITY.md")[8:]
        if line
    ]
    require(all(len(row) == 14 for row in ledger), "column count")
    require(len(ledger) == len(set(r[0] for r in ledger)), "duplicate ID")
    status = Counter(r[8] for r in ledger)
    gaps = Counter(
        line.split("|")[2].strip()
        for line in lines(HERE / "GAP_REGISTER.md")
        if line.startswith("| G")
    )
    print("Requirements", len(ledger), status, "gaps", gaps)
    require(
        sum(1 for row in ledger if re.fullmatch("P[0-9]+", row[0])) == 18, "probe count"
    )
    for folder in [
        HERE,
        HERE.parent / "experiments",
        HERE.parent / "architecture",
        HERE.parent / "runbooks",
        PIPE / "ai",
    ]:
        for page in folder.glob("*.md"):
            for path in re.findall(r"\]\(([^)]+)\)", page.read_text(encoding="utf8")):
                if "://" not in path:
                    require((page.parent / path.split("#")[0]).exists(), (page, path))
    changed = [
        row.split()[1]
        for row in lines(HERE / "FILE_INVENTORY.md")
        if row.startswith(("A ", "M "))
    ]
    require(
        len(changed) == len(set(changed))
        and all((ROOT / p).is_file() for p in changed),
        "inventory",
    )
    print("File records", len(changed))
    for name in ("v3_final", "v3_evidence", "replay_R0002", "replay_R0003"):
        path = PIPE / "dbt" / "target" / name / "run_results.json"
        require(
            sha(path) in (HERE / "TEST_EXECUTION_REPORT.md").read_text(encoding="utf8"),
            name,
        )
    checks = []
    for folder in ("v3_final", "v3_evidence", "replay_R0002", "replay_R0003"):
        result = json.loads(
            (PIPE / "dbt" / "target" / folder / "run_results.json").read_bytes()
        )
        for row in result["results"]:
            require(row["status"] in {"success", "pass"}, row["unique_id"])
            if row["unique_id"].startswith("test."):
                checks.append(row["unique_id"])
    cases = [json.loads(line) for line in lines(PIPE / "ai/evals/cases.jsonl")]
    ok, scores = gate(cases, {}, {}, "live")
    require(
        not ok and set(scores.values()) == {"NOT_EVALUATED"}, "absent live observations"
    )
    unit = TestLoader().discover(str(PIPE / "tests"))

    def test_ids(suite):
        for item in suite:
            if hasattr(item, "__iter__"):
                yield from test_ids(item)
            else:
                yield item.id()

    ids = list(test_ids(unit))
    require(not any("_FailedTest" in i for i in ids), "failed import")
    print(
        "Pipeline cases",
        len(ids),
        "dbt",
        len(set(checks)),
        len(checks),
        "SQL",
        len(read("evals/ground_truth.yaml")),
        "missing-data control",
        Counter(scores.values()),
    )
    baseline = json.loads((HERE / "pre_audit_sources.json").read_bytes())
    require(
        digest(baseline)
        == "8163bc8f7c1140359e171e7e0be79d06a792d652e5f06228d3df67e59e87fc21",
        "pre-audit baseline",
    )
    reviewed = json.loads((HERE / "reviewed_sources.json").read_bytes())
    require(sources() == reviewed["package"], "current source drift")
    for rel, checksum in reviewed["other"].items():
        require(sha(ROOT / rel) == checksum, "file drift " + rel)
    from runtime_audit import review

    require(len(review()) == 8, "runtime replay")
    thin = []
    report = (HERE.parent / "experiments/DEPLOYMENT_COMPARISON.md").read_text(
        encoding="utf8"
    )
    for rid in ["R0001", "R0002", "R0003", "R0100"]:
        for mode in ["manual", "sql", "dbt"] if rid == "R0100" else ["dbt"]:
            folder = PIPE / "reports/DEV" / rid / mode
            f = folder / "candidate.json"
            m = json.loads(f.read_bytes())
            require(m["state"] == "PREVIEW" and m["commit"] is None, "authority")
            require(
                digest(m["inputs"])
                == "dad5375e32e30b1e3f3dd7a1668d33f6239a6c4b250fda3a5bdfcb710d15c6c7"
                and m["release"] == rid
                and m["mode"] == mode,
                "source drift",
            )
            # These are archival previews. Explicitly check the intervening source changes.
            drift = {
                k
                for k in set(m["inputs"]) | set(baseline)
                if m["inputs"].get(k) != baseline.get(k)
            }
            require(
                drift
                == {
                    "ai/README.md",
                    "ai/release/snapshot.sql",
                    "ai/ci/render.py",
                    "ai/knowledge/catalog.py",
                    "ai/release/delivery.py",
                    "ai/release/deploy.sql",
                    "ai/search/create.sql.j2",
                    "ai/tools/registry.yaml",
                    "dbt/models/knowledge/glossary.sql",
                    "dbt/models/semantic/fracfocus/frac_ingredient_sv.sql",
                    "dbt/seeds/ontology/ont_term.csv",
                },
                "unreviewed preview drift",
            )
            require(sha(f) == digest(m) and sha(f) in report, "manifest")
            require(
                sha(OUTPUT / "snapshots" / (m["source"] + ".json")) == m["source"],
                "input digest",
            )
            verify(folder / "rendered", m["rendered"])
            if rid == "R0100":
                thin.append(digest(m["graph"]))
    require(len(set(thin)) == 1 and thin[0] in report, "graph")
    print(
        "PASS links, file presence, scenario status, dbt evidence, input and six preview digests"
    )


if __name__ == "__main__":
    audit()
