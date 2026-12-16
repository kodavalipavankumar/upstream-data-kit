"""Emit a redacted static reachability map and per-role execution checklist.

No evaluator text, model submission or SQL. Generates the two exact frozen
assignment files, opening only tracked case metadata. Local-only requirements
and approval records may be joined using --ledger.
"""

import argparse
import csv
from pathlib import Path
import os
from contextlib import contextmanager

from ai.ci.semantic import Target
from ai.ci.render import read
from ai.control_plane.qualification import MATRIX, REQUIRED, check
from ai.control_plane.trust import ROOT, decode
from ai.evals import runtime
from ai.orchestration.capabilities import build
from ai.release.snapshot import digest, canonical
from ops.lifecycle import checklist


@contextmanager
def redacted():
    """This CLI intentionally has no access to private validation inputs."""
    previous = os.environ.pop("OILGAS_VALIDATION_CATALOG", None)
    try:
        yield
    finally:
        if previous is not None:
            os.environ["OILGAS_VALIDATION_CATALOG"] = previous


def matrices():
    with redacted():
        jobs = list(runtime.matrix())
        runtime.validate_matrix(jobs)
        selected = {
            j["case"]
            for j in jobs
            if j["experiment"] != "E5" or j["topology"] != "router"
        }
        data = {
            "primary": list(runtime.matrix(release=True)),
            "comparison": [j for j in jobs if j["case"] in selected],
        }
    check(
        {k: digest(v) for k, v in data.items()} == MATRIX, "frozen job definition drift"
    )
    return data


def source(reg, agent, kind, logical):
    if kind == "session":
        return ["ai.control_plane.threads.Threads.begin"]
    if kind == "deny":
        return [
            "ai.control_plane.serve.Consumer.ask",
            "ai.control_plane.broker.Delegate.permits",
        ]
    if kind == "connector":
        return ["ai.mcp.native.native/" + key for key in sorted(reg["connectors"])]
    spec = reg["agents"].get(agent + "_AGENT", {})
    if kind == "search":
        return [
            "ai.orchestration.retrieval.verify/" + n for n in spec.get("search", [])
        ]
    if kind == "analyst":
        return [
            "ai.orchestration.queries.corroborate/" + n
            for n in spec.get("views", [])
            if not logical or n == logical
        ]
    return [
        "ai.orchestration.instruments.verify/" + n
        for n in spec.get("tools", [])
        if reg["tools"][n]["kind"] == kind
    ]


def map_cases(reg, cases, jobs, mode):
    from ops.experiments import endpoint, variants
    from ops.comparisons import arm

    rendered = {}
    if mode == "comparison":
        # Confirm real variant endpoint names before any protected input is loaded.
        with redacted():
            for name in sorted({arm(j) for j in jobs}):
                rendered[name] = variants(Target("DEV", "R0099"), name)

    facts = read("evals/ground_truth.yaml")
    out = []
    for job in jobs:
        case = cases[job["case"]]
        logical = facts[case["ref"]][0] if case["ref"] else None
        pathways = []
        for name in case["routes"]:
            nodes = [
                dict(kind=kind, bindings=source(reg, name, kind, logical))
                for kind in case["require"]
            ]
            if all(n["bindings"] for n in nodes):
                pathways.append(dict(agent=name, ordered=nodes))
        primary = mode == "primary"
        with redacted():
            entry = (
                "Gateway/Portal/Consumer"
                if primary
                else "ops.comparisons.explicit"
                if job["topology"] == "explicit"
                else endpoint(job)
            )
        treatment = None
        if not primary:
            selected = rendered[arm(job)]
            if job["topology"] != "explicit":
                check(entry in selected, "missing rendered DEV endpoint")
            treatment = dict(
                arm=arm(job),
                rendered=digest(selected),
                agents=sorted(selected),
                topology=job["topology"],
            )
        proof = (
            (
                "ai.evals.readback.adverse"
                if case["status"] in ("TIMEOUT", "DENIED")
                else "ai.evals.serving.score"
            )
            if primary
            else "ai.evals.runtime.assess"
        )
        out.append(
            dict(
                assignment=job,
                id=digest(job),
                entry=entry,
                routes=pathways,
                treatment=treatment,
                expected=case["status"],
                identity=job["role"],
                forbidden=case["forbid"],
                allow=case.get("allow", case["require"]),
                source=logical,
                reference=case["ref"],
                prior=case.get("prior"),
                evidence=[
                    proof,
                    "ops.protected.replay_primary"
                    if primary
                    else "ops.comparisons.replay_for",
                    "ops.qualification.collect",
                ],
                limitation="Static capability only. Treatment, native evidence and actual results require replay.",
                status="SOURCE_IMPLEMENTED" if pathways else "UNREACHABLE",
            )
        )
    return out


def release():
    inputs = [
        (
            "authority",
            "owner",
            "python -m ops.allowance status",
            "offline",
            "signed funding, cutoffs and unspent delegated capacity",
        ),
        (
            "source",
            "owner",
            "gh workflow run ci.yml --ref main",
            "offline",
            "reviewed private commit and CI run",
        ),
        (
            "native-git",
            "owner",
            "gh workflow run sync.yml --ref main --json < sync-input.json",
            "sync",
            "verified private SHA and sync run",
        ),
        (
            "dev-stage",
            "owner",
            "gh workflow run release.yml --ref lab-candidate --json < dev-stage-input.json",
            "candidate",
            "scoped stage receipt",
        ),
        (
            "dev-archive",
            "dev_ci",
            "python -m ai.release.archive <dev-bundle> prepare",
            "candidate",
            "read-only DEV source stage copy",
        ),
        (
            "dev-approve",
            "owner",
            "python -m ai.release.archive <dev-bundle> approve",
            "candidate",
            "scoped DEV managed grant readback",
        ),
        (
            "dev-deploy",
            "owner",
            "gh workflow run release.yml --ref lab-candidate --json < dev-deploy-input.json",
            "candidate",
            "pinned DEV delivery",
        ),
        (
            "dev-comparison",
            "owner",
            "gh workflow run compare.yml --ref lab-compare --json < compare-input.json",
            "compare",
            "independent deployment run ID",
        ),
        (
            "delivery-preflight",
            "owner",
            "python -m ops.delivery preflight",
            "offline",
            "immutable Native Git and workflow identities",
        ),
        (
            "dev-matrix",
            "validator",
            "python -m ops.comparisons check",
            "offline",
            "frozen comparison assignments",
        ),
        (
            "dev-install",
            "dev_ci",
            "python -m ops.comparisons install --candidate <dev-digest>",
            "compare",
            "E1 to E6 and alternative model pins",
        ),
        (
            "native-delivery",
            "dev_ci",
            "python -m ops.native build <dev-digest>",
            "validation + native_dbt",
            "manual and native dbt targets",
        ),
        (
            "delivery-readback",
            "dev_validator",
            "python -m ops.native observe <dev-digest>",
            "validation",
            "three approach delivery observation",
        ),
        (
            "delivery-replay",
            "dev_validator",
            "python -m ops.native replay <dev-digest>",
            "offline",
            "versioned observed DEV delivery results",
        ),
        (
            "sense-usage",
            "cost_reader",
            "python -m ops.native sense <dev-digest>",
            "monitor",
            "conditional Sense metering only",
        ),
        (
            "dev-run",
            "dev_validator",
            "python -m ops.comparisons run --candidate <dev-digest>",
            "compare",
            "encrypted assignment receipts",
        ),
        (
            "dev-replay",
            "dev_validator",
            "python -m ops.comparisons replay --candidate <dev-digest>",
            "offline",
            "all assignment dispositions",
        ),
        (
            "handoff",
            "owner",
            "python -m ops.delivery resume",
            "candidate",
            "immutable PROD receipt and run IDs",
        ),
    ]
    steps = []
    for name, actor, command, feature, result in inputs:
        steps.append(
            dict(
                stage=name,
                actor=actor,
                prerequisites=[steps[-1]["stage"]]
                if steps
                else ["approved trial, reviews, identities and independent keys"],
                command=command,
                budget=feature,
                artifact=result,
                success="authenticated readback matches approved scope",
                failure="mismatch or missing evidence",
                recovery="reconcile actual operation and held lease before resuming",
                status="REQUIRES_EVIDENCE",
            )
        )
    return dict(
        prerequisites=steps,
        actions={k: checklist(k) for k in ("promote", "renew", "rollback")},
        gates=sorted(REQUIRED),
        closeout=[
            dict(
                stage="reconcile",
                prerequisites=[
                    "all dispatches stopped",
                    "independent operation receipts",
                ],
                actor="monitor",
                command="python -m ops.allowance complete <completion-receipt>",
                budget="offline",
                artifact="reconciled durable ledger",
                success="all issued permits resolved and no outstanding operations",
                failure="missing provider terminal evidence",
                recovery="preserve holds and reconcile authoritative history",
                status="REQUIRES_EVIDENCE",
            ),
            dict(
                stage="shutdown-readback",
                prerequisites=[
                    "reconcile",
                    "end of approved window",
                    "scoped resources suspended",
                ],
                actor="owner",
                command="SHOW WAREHOUSES LIKE 'OILGAS_%'; SHOW CORTEX SEARCH SERVICES IN ACCOUNT; SHOW USERS LIKE 'OILGAS_%'; SHOW RESOURCE MONITORS;",
                budget="metadata",
                artifact="timestamped private resource status and IDs",
                success="all project compute, Search serving and indexing suspended, temporary identities disabled",
                failure="unexpected live resource",
                recovery="close dispatch, suspend affected project resources and repeat readback",
                status="REQUIRES_EVIDENCE",
            ),
            dict(
                stage="settle",
                prerequisites=[
                    "shutdown-readback",
                    "posted usage and delayed-service evidence",
                ],
                actor="monitor",
                command="python -m ops.allowance settle <settlement-receipt>",
                budget="offline",
                artifact="signed metering and posted usage reconciliation",
                success="all service and warehouse charges evidenced",
                failure="unmatched, delayed or contested charge",
                recovery="retain exposure until provider data reconciles",
                status="REQUIRES_EVIDENCE",
            ),
        ],
        sequence=[
            "fresh A",
            "distinct serving change B",
            "B to validated A",
            "audit A",
            "audit B",
        ],
        envelope="Only signed trial leases. Include indexing, serving, AI, control and background holds. No automatic retries.",
    )


def mandatory(path):
    with path.open("r", encoding="utf8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    check(
        len({r["ID"] for r in rows}) == len(rows) == 228
        and all(r["Method"] and r["Exit criterion"] for r in rows),
        "mandatory traceability",
    )
    return rows


def generate(ledger=None):
    data = matrices()
    cases = {}
    for line in (ROOT / "ai/evals/cases.jsonl").read_bytes().splitlines():
        row = decode(line)
        cases[row["id"]] = {
            k: v
            for k, v in row.items()
            if k in {"ref", "status", "routes", "require", "allow", "forbid", "prior"}
        }
    report = dict(
        checklist=release(),
        matrix=MATRIX,
        classification="SOURCE_IMPLEMENTED",
        runtime_verified=False,
    )
    for key, jobs in data.items():
        reg = build(Target("PROD" if key == "primary" else "DEV", "R0099"))
        report[key] = map_cases(reg, cases, jobs, key)
    if ledger:
        report["mandatory"] = mandatory(ledger)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path)
    p.add_argument("--ledger", type=Path)
    args = p.parse_args()
    result = generate(args.ledger)
    if args.output:
        dest = args.output.resolve()
        check(
            not dest.is_relative_to(ROOT.parent)
            or dest.is_relative_to(ROOT / "reports"),
            "private output required",
        )
        dest.mkdir(mode=0o700, exist_ok=True, parents=True)
        for k, n in (
            ("primary", "optimized-primary"),
            ("comparison", "optimized-dev-comparisons"),
        ):
            write(
                dest / (n + ".jsonl"),
                b"".join(canonical(r["assignment"]) + b"\n" for r in result[k]),
            )
        write(dest / "reachability.json", canonical(result))
        write(dest / "checklist.json", canonical(result["checklist"]))
    missing = [
        r["id"] for k in MATRIX for r in result[k] if r["status"] == "UNREACHABLE"
    ]
    print(
        "Static only",
        {k: len(result[k]) for k in MATRIX},
        "mandatory",
        len(result.get("mandatory", [])),
        "missing",
        len(missing),
    )
    check(not missing, "unreachable routes")


def write(path, raw):
    if path.exists():
        check(
            not path.is_symlink() and path.read_bytes() == raw,
            "preserve existing artifacts",
        )
    else:
        with path.open("xb") as f:
            f.write(raw)


if __name__ == "__main__":
    main()
