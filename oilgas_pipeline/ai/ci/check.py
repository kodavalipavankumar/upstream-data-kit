"""Offline release inputs, cases, skills, workflow pins and hygiene checks."""

import json
import re
import subprocess
import yaml
from ai.ci.semantic import ROOT, Target
from ai.ci.render import render, read
from ai.release.package import sources
from ai.knowledge.catalog import Resolver


def check():
    paths = sources()
    for p in paths:
        s = (ROOT / p).read_text(encoding="utf8")
        if re.search(
            r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,}",
            s,
        ):
            raise ValueError("possible secret in " + p)
        if p.endswith((".yml", ".yaml")):
            yaml.safe_load(s)
    if (ROOT.parent / ".git").exists():
        tracked = (
            subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT.parent)
            .decode()
            .split("\0")
        )
        for rel in tracked:
            if not rel:
                continue
            raw = (ROOT.parent / rel).read_text(encoding="utf-8-sig")
            if re.search(
                r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,}",
                raw,
            ):
                raise ValueError("secret in tracked file " + rel)
            if rel.endswith("/ai/evals/cases.jsonl") and any(
                c.get("question")
                for c in map(json.loads, raw.splitlines())
                if c["split"] == "holdout"
            ):
                raise ValueError("protected question in distribution")
            if re.search(
                r"(?i)(OilGasDemo/|oilgas_output/|\.venv/|dbt_packages/|/target/|connections\.toml|\.env$|\.(p8|pem|key|pdf|zip|parquet|duckdb)$)",
                rel,
            ):
                raise ValueError("excluded path in index")
    cases = [
        json.loads(line)
        for line in (ROOT / "ai/evals/cases.jsonl")
        .read_text(encoding="utf8")
        .splitlines()
    ]
    ids = {c["id"] for c in cases}
    suites = read("evals/suites.yaml")
    if len(ids) != len(cases) or any(set(sel) - ids for sel in suites.values()):
        raise ValueError("case catalog")
    for case in cases:
        if case.get("prior", case["id"]) not in ids or set(case["require"]) & set(
            case["forbid"]
        ):
            raise ValueError("invalid conversation or tools")
        if (
            "search" in case["require"]
            and case["status"] == "OK"
            and not case.get("labels")
        ):
            raise ValueError("evidence label missing")
    for split in ("development", "holdout"):
        if {c["id"] for c in cases if c["split"] == split} != set(suites[split]):
            raise ValueError("case split mismatch")
    if (set(suites["holdout"]) | set(suites["development"])) != ids or set(
        suites["holdout"]
    ) & (
        set(suites["development"]) | set(suites["smoke"]) | set(suites["post_promote"])
    ):
        raise ValueError("holdout overlap")
    if {c["ref"] for c in cases if c["ref"]} != set(read("evals/ground_truth.yaml")):
        raise ValueError("reference ids")
    target = Target("DEV", "R0001")
    Resolver(target, lab=True)
    for i in range(1, 7):
        bundle = render(target, experiment="E" + str(i))
        if any("{{" in x or "GOLD_PROD" in x for x in bundle.values()):
            raise ValueError("unresolved artifact")
    from ai.evals.runtime import matrix, validate_matrix

    validate_matrix(list(matrix()))
    if {j["case"] for j in matrix(release=True)} != ids:
        raise ValueError("incomplete release suite")
    from ops.account import JOBS

    workflows = ROOT.parent / ".github/workflows"
    if workflows.exists():
        for name, (_, branch, _) in JOBS.items():
            job = (
                workflows / ("release.yml" if name == "candidate" else name + ".yml")
            ).read_text(encoding="utf8")
            if not all(
                key in job
                for key in (
                    "refs/heads/" + branch,
                    "github.event.repository.private",
                    "github.sha == inputs.sha",
                    "persist-credentials: false",
                    "id-token: write",
                )
            ):
                raise ValueError("identity or SHA check " + name)
    for file in workflows.glob("*.yml"):
        raw = file.read_text(encoding="utf8")
        if "pull_request_target" in raw or "jobs" not in yaml.safe_load(raw):
            raise ValueError("workflow")
        for action in re.findall(r"uses:\s*(\S+)", raw):
            if not re.fullmatch(r"[\w/-]+@[a-f0-9]{40}", action):
                raise ValueError("action pin")
    print(
        "Checked",
        len(paths),
        "source files,",
        len(ids),
        "cases, E1-E6 and workflow action pins",
    )


if __name__ == "__main__":
    check()
