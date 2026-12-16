"""Rebuild replacement release evidence from immutable Git objects and private receipts.

Run with python docs/implementation/verify_replacements.py. This verifies recorded
delivery, not release eligibility, request accuracy, or ongoing serving health.
"""

from collections import Counter
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import re
import subprocess
import sys
from zipfile import ZipFile

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ai.release.archive import archive  # noqa: E402
from ai.release.snapshot import digest, sha, canonical  # noqa: E402
from ai.release.inventory import inventory  # noqa: E402
from ai.ci.semantic import Target  # noqa: E402
from ai.ci.full import verified_queries  # noqa: E402
from ops.custody import BUILDER, OWNER, handoff  # noqa: E402

RUN = ROOT / "reports/runtime"
COMMIT = "f04e5939b59cace14a828ae198beca2bbbdbb938"
BASE = RUN / ("hardening-" + COMMIT[:10])


def require(condition, label):
    if not condition:
        raise ValueError(label)


def get(name, folder=RUN):
    return json.loads((folder / (name + ".json")).read_bytes())


def source():
    z = subprocess.check_output(
        ["git", "archive", "--format=zip", COMMIT, "oilgas_pipeline"], cwd=ROOT.parent
    )
    with ZipFile(BytesIO(z)) as src:
        return {
            k.removeprefix("oilgas_pipeline/"): src.read(k)
            for k in src.namelist()
            if not k.endswith("/")
        }


def check_queries(ids):
    require(
        len(set(ids)) == len(ids)
        and all(isinstance(q, str) and re.fullmatch("[a-f0-9-]{36}", q) for q in ids),
        "missing or duplicate query identity",
    )


def verify(env, n, git, checkout):
    rid = f"R{n:04}"
    t = Target(env, rid)
    label = env + rid
    build = "hard7dbt01" if label == "DEVR0007" else "fresh" + label
    path = RUN / ("hard7install02" if label == "DEVR0007" else f"install{env}{n}a")
    manifest = get("candidate", path)
    deployment = get("deployment", path)
    graph = get("graph", path)
    receipt = get("archive", path)
    custody = get("custody-" + label)
    prep = get(build + "-dbt")
    review = get("carry-" + label)["review"]
    pkg = BASE / label
    expected = get("independent-checkout", BASE)["pins"][label]
    require(
        graph["commit"] == manifest["commit"] == receipt["commit"] == COMMIT
        and (manifest["environment"], manifest["release"]) == (env, rid),
        "wrong source",
    )
    require(
        get("candidate", pkg) == manifest
        and receipt == get("archive", pkg) == custody["archive"] == prep["archive"],
        "archive receipt",
    )
    require(
        receipt["manifest"] == custody["manifest"] == digest(manifest)
        and receipt["archive"] == expected,
        "manifest binding",
    )
    files = {k: (path / "rendered" / k).read_bytes() for k in manifest["rendered"]}
    payload = {"manifest.json": canonical(manifest)}
    for kind, raw, pins in (
        ("source", git, manifest["inputs"]),
        ("rendered", files, manifest["rendered"]),
    ):
        for k, v in pins.items():
            require(sha256(raw[k]).hexdigest() == v, "altered member " + k)
            payload[kind + "/" + k] = raw[k]
    require(
        sha256(archive(payload)).hexdigest()
        == sha(path / "release.zip")
        == sha(pkg / "release.zip")
        == expected,
        "checkout or archive drift",
    )
    members = set(payload) - {"manifest.json"}
    require(
        members == set(custody["stage"]) == set(custody["work"]), "staged inventory"
    )
    check_queries(
        [
            custody["copy"],
            custody["verified"],
            *custody["work"].values(),
            *custody["stage"].values(),
        ]
    )
    require(
        len(review["terms"]) == 11
        and len(review["decisions"]) == 7
        and review["source"] == manifest["source"]
        and review["corpus"] == manifest["corpus"],
        "authorization",
    )
    inv = inventory(RUN / build, env.lower(), rid)
    statuses = Counter(x["status"] for x in get("run_results", RUN / build)["results"])
    require(
        inv == prep["inventory"] and statuses == {"success": 76, "pass": 90},
        "dbt receipts",
    )
    # Run the original reviewed closure compiler. The working tree may now
    # contain a later compiler or different deployment inputs.
    rebuilt = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "ai.release.closure",
                str(path),
                str(RUN / build),
                "--executed",
            ],
            cwd=checkout,
        )
    )
    require(
        graph == prep["graph"] == rebuilt
        and deployment["closure"] == digest(graph)
        and digest(inv) == graph["build"],
        "dependency closure",
    )
    require(
        sum(k.startswith("skill/") for k in graph["definitions"]) == 17,
        "skill inventory",
    )
    require(set(deployment["documents"]) == set(review["decisions"]), "revision reads")
    pins = deployment["pins"]
    require(
        set(pins) == set(graph["agents"]) == set(deployment["versions"])
        and len(pins) == (9 if env == "DEV" else 7),
        "agents",
    )
    for name, pin in pins.items():
        body = yaml.safe_load(files["agents/" + name.lower() + "/agent_spec.yaml"])
        require(
            pin == "VERSION$3" and digest(body) == deployment["versions"][name]["spec"],
            "pin " + name,
        )
    refs = get("ex" + str(n) + env.lower() + "01")
    statements = verified_queries(t)
    require(
        refs["manifest"] == digest(manifest)
        and len(statements) == 23
        and statements.keys()
        == deployment["examples"].keys()
        == refs["queries"].keys(),
        "examples",
    )
    for key, result in refs["queries"].items():
        require(
            result["definition"] == digest(statements[key])
            and result["agrees"] is True
            and result["count"] == deployment["examples"][key]["rows"] > 0,
            key,
        )
    check_queries(
        [
            x["query"]
            for family in (
                refs["queries"],
                deployment["examples"],
                deployment["documents"],
                deployment["versions"],
            )
            for x in family.values()
        ]
    )
    summary = dict(
        commit=COMMIT,
        archive=expected,
        manifest=digest(manifest),
        source=manifest["source"],
        corpus=manifest["corpus"],
        configuration=manifest["config"],
        build=graph["build"],
        closure=digest(graph),
        dbt=statuses,
        stage_files=len(members),
        pins=pins,
        documents=len(review["decisions"]),
        terms=len(review["terms"]),
        examples=len(statements),
        qualified=False,
    )
    if env == "PROD":
        verify_handoff(n, graph, summary, deployment)
    inputs = [
        path / f
        for f in (
            "archive.json",
            "candidate.json",
            "release.zip",
            "deployment.json",
            "graph.json",
            "attempt.jsonl",
        )
    ] + [RUN / build / f for f in ("manifest.json", "run_results.json")]
    inputs.extend(
        RUN / (f + ".json")
        for f in [
            "carry-" + label,
            "custody-" + label,
            build + "-dbt",
            "ex" + str(n) + env.lower() + "01",
        ]
    )
    if env == "PROD":
        inputs.extend(
            RUN / (f + ".json") for f in ["handoff-" + rid, f"ind{n}a-verified"]
        )
        inputs.extend(RUN.glob(f"ind{n}a-table*.json"))
        inputs.append(RUN / ("handoff-" + rid + ".jsonl"))
    summary["receipts"] = {
        str(f.relative_to(RUN).as_posix()): sha(f) for f in sorted(inputs)
    }
    return dict(
        summary=summary,
        source_files=manifest["inputs"],
        rendered=manifest["rendered"],
        graph=graph,
    )


def verify_handoff(n, graph, summary, deployment):
    rid = graph["release"]
    receipt = get("handoff-" + rid)
    journal = [
        json.loads(x)
        for x in (RUN / ("handoff-" + rid + ".jsonl")).read_bytes().splitlines()
    ]
    proof = get(f"ind{n}a-verified")
    grants = receipt["grants"]
    require(
        not grants["PROD_DEPLOY"] and not handoff(graph, [], grants["RELEASE_OWNER"]),
        "builder or ownership drift",
    )
    require(
        receipt["manifest"] == summary["manifest"] == proof["manifest"]
        and receipt["journal"] == digest(journal),
        "handoff receipt",
    )

    def prior(name):
        return get("rights7a-" + name.removeprefix("OILGAS_"))["rows"]

    require(
        [x["sql"] for x in journal] == handoff(graph, prior(BUILDER), prior(OWNER)),
        "transfer scope",
    )
    check_queries([x["id"] for x in journal])
    require(
        len(proof["tables"]) == 36
        and proof["docs"].keys() == deployment["documents"].keys(),
        "validator coverage",
    )
    queries = []
    for i, name in enumerate(sorted(proof["tables"])):
        pair = get(f"ind{n}a-table{i}")
        for persona in ("owner", "validator"):
            p = pair[persona]
            require(
                p["table"] == name
                and p["identity"]
                == proof["tables"][name]
                == digest([name, p["schema"], p["partitions"]]),
                "physical fingerprint",
            )
            queries.append(p["query"])
    for phase in ("initial", "final"):
        require(proof[phase].keys() == deployment["pins"].keys(), "second readback")
        for name, value in proof[phase].items():
            require(
                value["version"] == deployment["pins"][name]
                and value["body"] == deployment["versions"][name]["spec"],
                "independent pin",
            )
            queries.append(value["query"])
    check_queries(queries)
    summary.update(
        materialized_tables=len(proof["tables"]),
        handoff=receipt["journal"],
        independent_queries=len(queries),
    )


def parity():
    manual = get("r7lab1manual")["results"]
    automated = get("compare7a-proof")
    native = get("r7lab1native")
    versions = get("lab7readback")
    require(
        automated["job"]["state"] == "success"
        and set(versions) == {"MANUAL", "SQLJOB", "DBTJOB"},
        "comparison coverage",
    )
    require(set(manual) == set(native) and len(manual) == 23, "manual inventory")
    for key, row in manual.items():
        other = {**native[key], **{k: v[key] for k, v in automated["results"].items()}}
        require(
            set(other) == {"AI", "SQL", "DBT", "SQLJOB", "DBTJOB"}
            and all(
                r["count"] == row["count"] and r["checksum"] == row["checksum"]
                for r in other.values()
            ),
            "parity " + key,
        )
    for path, proof in versions.items():
        require(
            len(proof) == 9
            and all(
                v["normalized"] == versions["MANUAL"][k]["normalized"]
                for k, v in proof.items()
            ),
            "agent parity",
        )
        agents = (
            get("r7lab1agents") if path == "MANUAL" else automated["versions"][path]
        )
        v = agents["VOLVE_AGENT"]
        require(
            v["failure"][0] == 99163
            and v["baseline"]["version"]
            == v["recovered"]["version"]
            != v["changed"]["version"],
            "lab recovery",
        )
    return dict(
        job=automated["job"],
        examples=len(manual),
        paths=sorted(versions),
        agent_specs=sum(map(len, versions.values())),
    )


def main():
    tree = source()
    with TemporaryDirectory() as restored:
        checkout = Path(restored) / "oilgas_pipeline"
        for name, raw in tree.items():
            member = checkout / name
            require(
                member.resolve().is_relative_to(checkout.resolve()), "unsafe Git member"
            )
            member.parent.mkdir(exist_ok=True, parents=True)
            member.write_bytes(raw)
        evidence = {
            env + str(n): verify(env, n, tree, checkout)
            for env in ("DEV", "PROD")
            for n in (7, 8)
        }
    result = dict(graphs=evidence, comparison=parity())
    raw = canonical(result)
    for label, record in evidence.items():
        s = record["summary"]
        print(
            label,
            len(record["graph"]["order"]),
            s["stage_files"],
            s["dbt"],
            s["examples"],
            len(s["pins"]),
            s["archive"][:12],
        )
    filename = RUN / "replacement-evidence.json"
    if filename.exists():
        require(filename.read_bytes() == raw, "evidence index drift")
    else:
        with filename.open("xb") as f:
            f.write(raw)
    print("Delivery evidence", sha(filename), "No promotion authority")


if __name__ == "__main__":
    main()
