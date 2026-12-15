"""Regenerate the requirement ledger from the reviewed plan and evidence records."""

from collections import Counter
from reassess import reconcile
from pathlib import Path
import re

HERE = Path(__file__).parent
ROOT = HERE.parents[2]
plan = (ROOT / "AGENTS_CICD_PLAN.md").read_text(encoding="utf8").splitlines()
rows = []
proof = {}
for line in (HERE / "evidence.tsv").read_text(encoding="utf8").splitlines():
    if line and not line.startswith("#"):
        key, state, evidence = line.split("|")
        for item in key.split():
            assert item not in proof
            proof[item] = state, evidence


def add(
    key,
    section,
    phase,
    kind,
    requirement,
    path,
    obj,
    test,
    dependency,
    fallback,
    block="",
):
    default = (
        "DEFERRED_OPTIONAL"
        if kind == "optional"
        else "BLOCKED"
        if block
        else "NOT_STARTED"
    )
    status, result = proof.get(key, (default, "Unexecuted"))
    if status == "BLOCKED" and result == "Unexecuted":
        if key.startswith("SV"):
            result = "Local expression run · native DDL and Analyst pending"
        elif (
            key.startswith(("SK", "TL", "CSS"))
            or key.endswith("_AGENT")
            or key == "MASTER_ORCHESTRATOR"
        ):
            result = "Local spec rendering only · runtime pending"
        elif key.startswith("E23"):
            result = "DuckDB policy experiment only · no Cortex score"
        elif key.startswith("P"):
            result = "See ai/PROBES.md for observed metadata and probe constraints"
    assert key not in {r[0] for r in rows}
    rows.append(
        [
            key,
            section,
            kind,
            phase,
            requirement,
            dependency,
            path,
            obj,
            status,
            test,
            result,
            "Live proof in RUNTIME.md"
            if status == "RUNTIME_VERIFIED"
            else "Partial, see evidence"
            if status == "IN_PROGRESS"
            else "Failed on trial"
            if status == "FAILED"
            else "Inventory only"
            if key == "META"
            else "GitHub inventory"
            if key == "HY1"
            else "Pending"
            if block and status == "BLOCKED"
            else "Local scope",
            block or "See gap register",
            fallback,
        ]
    )


def table(start, end):
    for i in range(start, end + 1):
        line = plan[i - 1]
        if line.startswith("| ") and "---" not in line:
            yield (
                i,
                [v.strip().replace(chr(96), "") for v in line.strip("|").split("|")],
            )


for i, v in table(2480, 2501):
    if len(v) == 3 and v[0] != "Probe in isolated SANDBOX / controlled bootstrap":
        add(
            "P" + str(i),
            "18.1",
            "0",
            "mandatory",
            v[0],
            "ai/bootstrap, ai/PROBES.md",
            v[0],
            v[1],
            "Inventory",
            v[2],
            "B1" if "Git" not in v[0] else "B2",
        )
for i, v in table(255, 280):
    if re.match("SV[0-9]", v[0]):
        add(
            v[0][:4],
            "5",
            "2/4",
            "mandatory",
            v[1],
            "dbt/models/semantic",
            v[0],
            v[2] + " vs independent SQL",
            "Gold",
            "direct SQL",
            "B1",
        )
for i, v in table(234, 246):
    if "_AGENT" in v[0] or v[0] == "MASTER_ORCHESTRATOR":
        add(
            v[0],
            "4",
            "2–6",
            "mandatory",
            v[1],
            "ai/agents",
            v[0],
            v[4] + " · trace " + v[2] + " / " + v[3],
            "SV, tools",
            "explicit client",
            "B1",
        )
for start, end, tag, sec, phase, src in [
    (621, 643, "SK", "8.1", "5", "ai/skills"),
    (663, 683, "TL", "8.2", "5", "ai/tools"),
    (359, 369, "CSS", "7.1", "5", "ai/search"),
    (2346, 2364, "Q", "16.1", "6", "ai/evals"),
    (2391, 2412, "E", "16.4", "6", "ai/evals"),
]:
    for i, v in table(start, end):
        if tag == "SK" and not v[0].endswith("/"):
            continue
        if tag == "TL" and "(" not in v[0]:
            continue
        if tag == "CSS" and "SEARCH" not in v[0]:
            continue
        if tag == "E" and not re.match("E[1-6] ", v[0]):
            continue
        if tag == "Q" and len(v) != 3:
            continue
        optional = "(optional)" in v[0] or "(extension)" in v[0]
        add(
            tag + str(i),
            sec,
            phase,
            "optional" if optional else "mandatory",
            v[0],
            src,
            "Frozen holdout" if tag == "E" else v[1],
            (
                f"Skills {v[2]}, resolver {v[3]}, retrieval {v[4]} paired against fixed data"
                if tag == "E"
                else " / ".join(v[2:])
            )
            + " · runtime evidence",
            "release, permissions",
            "bounded local test",
            "B1",
        )
for line in (HERE / "contracts.txt").read_text(encoding="utf8").splitlines():
    if not line or line.startswith("#"):
        continue
    group, sec, phase, path, obj, dep, test, fallback, block, items = line.split("|")
    for j, req in enumerate(items.split("~"), 1):
        add(
            group + str(j) if "~" in items else group,
            sec,
            phase,
            "optional"
            if group == "OPT"
            else "conditional"
            if group == "COND"
            else "mandatory",
            req,
            path,
            obj,
            test,
            dep,
            fallback,
            block,
        )
assert not proof.keys() - {r[0] for r in rows}, proof.keys() - {r[0] for r in rows}
reconcile(rows)
counts = Counter(r[8] for r in rows)
summary = f"{len(rows)} requirements. " + ", ".join(
    f"{k} {counts[k]}"
    for k in "RUNTIME_VERIFIED LOCAL_TEST_PASSED BLOCKED IN_PROGRESS IMPLEMENTED_NOT_TESTED NOT_STARTED FAILED VERIFIED_UNSUPPORTED_WITH_FALLBACK DEFERRED_OPTIONAL".split()
)
table_header = "ID|V3|Scope|Phase|Requirement|Depends on|Sources under pipeline unless noted|Objects or consumer|Status|Required test and exit criterion|Actual result or evidence|Runtime|Blocker or limits|Fallback"
(HERE / "REQUIREMENTS_TRACEABILITY.md").write_text(
    "# V3 requirement ledger\n\n"
    + summary
    + "\n\nIDs ending in plan line numbers use the frozen attachment. Local tests never confer live acceptance. B codes resolve in BLOCKERS.md. Paths can identify intended owners of blocked work. Regenerate with python docs/implementation/trace.py.\n\n"
    + table_header
    + "\n"
    + "|".join(["---"] * 14)
    + "\n"
    + "".join("|".join(r) + "\n" for r in rows),
    encoding="utf8",
)
print(summary)
print(Counter(re.sub(r"\d+$", "", r[0]) for r in rows))

# Verification routing for the optimized campaign. Never change requirement states from this selector.
methods = {
    "META": "Account inventory and billing readback",
    "P": "Named restricted account capability probe plus supported fallback",
    "BASE": "Frozen file and source reconciliation",
    "HY": "Index and full Git history scan",
    "ISO": "dbt namespace parse plus restricted negative reads",
    "SN": "Immutable source, compiled graph and stage SHA comparison",
    "SEC": "Independent persona, effective grants and resource probes",
    "BR": "SQL bridge, grain, duplicate and null assertions",
    "MET": "dbt contract and independent typed SQL",
    "SV": "Semantic example, independent SQL, Analyst and Studio assertions",
    "SK": "Imported bytes and selected specialist tool trace",
    "TL": "Direct SQL boundary checks and bound specialist call",
    "CSS": "Filtered Search hits, ACL and revocation checks",
    "K": "Reviewed source, terminology, SHA, scope and direct Search",
    "UI": "Named Studio, chart or model experiment",
    "RAG": "Paired trace and SQL or approved supporting spans",
    "DAG": "Local envelope invariants and observed specialist evidence",
    "LIVE": "Named account experiment with exact endpoint and principal",
    "MC": "Managed client and separately consented provider",
    "REL": "Full graph, independent seal, actual routing and recovery",
    "CD": "CI job and deployment evidence for the named transition",
    "EV": "Deterministic harness check plus observed case records",
    "RUN": "Matched runs, release and persona receipts",
    "DOC": "Artifact and acceptance evidence review",
}
questions = dict(
    zip(
        range(2346, 2365),
        (
            "001",
            "005",
            "007",
            "008",
            "009",
            "010",
            "011",
            "018",
            "033",
            "014",
            "034",
            "015",
            "035",
            "024",
            "036",
            "021",
            "020/046",
            "023",
            "037/038",
        ),
    )
)
coverage = []
for row in rows:
    key = row[0]
    if row[2] != "mandatory":
        continue
    group = re.sub(r"\d+$", "", key)
    if group == "Q":
        method = "Primary OG" + questions[int(key[1:])].replace("/", " / OG")
    elif group == "E":
        method = (
            "DEV E" + str(int(key[1:]) - 2393) + " matched ablation and split controls"
        )
    elif group.endswith("_AGENT") or key == "MASTER_ORCHESTRATOR":
        method = "Direct pinned call, actual child trace and failure control"
    else:
        method = methods[group]
    if row[8] == "RUNTIME_VERIFIED":
        dependency = "Scoped live observation, invalidate on dependency change"
    elif key in {"P2495", "Q2364", "MC1", "MC3", "MC4"}:
        dependency = "Protected persona, timeout and contract drift verification"
    elif key in {"P2493", "P2496", "P2492", "P2490"}:
        dependency = "Capability probe pending or partial, fallback retained"
    elif key in {
        "CD6",
        "CD12",
        "CD13",
        "CD14",
        "CD15",
        "LIVE3",
        "RUN6",
        "REL4",
        "TL672",
    }:
        dependency = "Outstanding implementation or installation plus runtime proof"
    elif key in {"K8", "SV03", "SV08", "SV09"}:
        dependency = "Corrected defect requires exact release regression"
    elif key.startswith("E239") or key in {"RUN2", "RUN4", "RUN5"}:
        dependency = "Use matched observations, omit redundant combinations"
    elif row[8] == "LOCAL_TEST_PASSED":
        dependency = "Local proof only, retain live exit criteria"
    else:
        dependency = "Runtime or independent evidence outstanding"
    coverage.append("\t".join((key, row[8], method, dependency, row[9], row[10])))
assert len(coverage) == 228
(HERE / "mandatory_evidence.tsv").write_text(
    "ID\tStatus\tMethod\tDisposition\tExit criterion\tEvidence\n"
    + "\n".join(coverage)
    + "\n",
    encoding="utf8",
)
