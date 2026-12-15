"""Map each originally blocked unit to an active dependency, independently of local coverage."""

from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent


def dependency(key):
    if (
        key.startswith("E239")
        or key.startswith("Q23")
        and key not in ("Q2355", "Q2357", "Q2364")
    ):
        return (
            "Missing runtime evidence",
            "B5",
            "Run the named frozen case or condition under the tested principal and independently score its typed results",
        )
    if key == "TL672":
        return (
            "Missing runtime evidence",
            "B4",
            "Verify the deployed tool selection, downstream result and read-only boundary for the requested dataset",
        )
    if key in {"KNOWLEDGE_AGENT", "DOCUMENTS_AGENT", "LIVE2", "Q2355", "Q2357"}:
        return (
            "Missing runtime evidence",
            "B4",
            "Replay the corrected DEV identity on the sealed candidate and check page support and wrong-scope denial",
        )
    if key.startswith("SV") or key in {"UI2", "UI3", "UI4", "UI5", "P2483", "P2491"}:
        return (
            "Missing dependency",
            "B1",
            "Complete the remaining independent grouped metric, boundary and Studio assertions for this resource",
        )
    if key.startswith("SK") or key in {"LIVE5", "LIVE4", "P2487"}:
        return (
            "Missing dependency",
            "B1",
            "Verify remaining specialist skill selections, old-version invariance and protected role coverage",
        )
    if key in {
        "P2484",
        "SEC5",
        "LIVE1",
        "LIVE9",
        "SEC8",
        "RUN3",
        "CD16",
        "CD17",
        "CD4",
        "CD5",
        "CD8",
        "GIT",
        "SEC1",
    }:
        return (
            "Missing dependency",
            "B4",
            "Verify grant isolation, active dependency integrity and recovery on the exact sealed candidate",
        )
    if key in {
        "TL667",
        "TL668",
        "P2497",
        "LIVE8",
        "RUN2",
        "CROSS_DOMAIN_AGENT",
        "MASTER_ORCHESTRATOR",
    }:
        return (
            "Missing dependency",
            "B4",
            "Require deterministic role and source verification through the nested tool result and release harness",
        )
    if key in {"P2495", "COND4", "Q2364"}:
        return (
            "Missing runtime evidence",
            "B3",
            "Exercise protected role, listing drift and stale endpoint recovery after successful DEV OAuth",
        )
    if key in {
        "LIVE3",
        "CD12",
        "CD13",
        "CD14",
        "CD15",
        "RUN6",
        "P2498",
        "REL4",
        "RAG4",
    }:
        return (
            "Missing dependency",
            "B4",
            "Verify the sealed graph, independent evidence, access policy and retained authorized fallback",
        )
    if key in {"P2489", "CD3", "CD6", "P2494", "CD7", "SEC7", "CD9", "CD10", "CD11"}:
        return (
            "Missing project configuration",
            "B2",
            "Keep WIF separated and verify outstanding branch, PR, replay and drift cases",
        )
    if key in {
        "UI1",
        "UI6",
        "P2496",
        "COND1",
        "COND2",
        "P2493",
        "COND6",
        "P2492",
        "LIVE6",
    }:
        return (
            "Missing dependency",
            "B1",
            "Validate the native interface under restricted access and collect exact feature evidence",
        )
    return (
        "Missing runtime evidence",
        "B5",
        "Collect exact role and case evidence, reconcile delayed usage after each window",
    )


def reconcile(rows):
    keys = (HERE / "initial_blocks.txt").read_text(encoding="utf8").splitlines()
    assert len(keys) == len(set(keys)) == 151
    by_id = {r[0]: r for r in rows}
    result = []
    for key in keys:
        row = by_id[key]
        category, block, next_step = dependency(key)
        if row[8] == "RUNTIME_VERIFIED":
            category, block, next_step = "Observed", "Closed for named scope", row[10]
            row[12] = "See RUNTIME.md for scope"
        elif row[8] == "IN_PROGRESS":
            next_step = row[10] + " · " + next_step
            row[12] = block + " · " + category
        if row[8] == "BLOCKED":
            row[12] = block + " · " + category
        result.append("|".join([key, row[4], category, block, row[8], next_step]))
    (HERE / "REASSESSMENT.md").write_text(
        "# Original blocked requirements · continuation review\n\n"
        "One row per original BLOCKED ID. Category identifies the first dependency after the owner expanded scope. "
        "An implementation prerequisite is work in the active queue. The [current ledger](REQUIREMENTS_TRACEABILITY.md) gives acceptance evidence and [gates](BLOCKERS.md) give the latest state. "
        "The current free entitlement and delayed usage reserve govern live batches. No unexecuted capability has an unsupported verdict.\n\n"
        "ID|Requirement|Reclassified cause|Gate|Current status|Required proof\n---|---|---|---|---|---\n"
        + "\n".join(result)
        + "\n",
        encoding="utf8",
    )
    print("Reassessed", Counter(line.split("|")[2] for line in result))
