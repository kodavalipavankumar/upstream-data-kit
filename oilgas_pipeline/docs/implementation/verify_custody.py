"""Reconstruct the release graph from readbacks, immutable files and actual dbt receipts."""

from pathlib import Path
import sys
import json
import re
import hashlib
import io
import tarfile
import subprocess
import tempfile
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ai.release.snapshot import sha, digest, OUTPUT  # noqa: E402
from ai.release.inventory import inventory  # noqa: E402
from ai.ci.semantic import Target, views  # noqa: E402
from ai.ci.render import skill  # noqa: E402
from ai.release.closure import validate_observed  # noqa: E402
from ai.control_plane.evidence import definition  # noqa: E402

RUN = ROOT / "reports/runtime"
BUNDLE = RUN / "release-r0002-f"


def load(name, folder=BUNDLE):
    return json.loads((folder / (name + ".json")).read_bytes())


def norm(text):
    parts = re.split("('(?:''|[^'])*')", text.strip().rstrip(";"))
    s = "".join(
        (
            re.sub(
                r"(?i)(semantic_view\()(OILGAS_\w+\.\w+\.\w+)",
                lambda m: m[1] + m[2].upper(),
                p,
            )
            if i % 2
            else re.sub(
                r"\s+", "", p.lower().replace("create or replace", "create")
            ).replace("withsynonyms=", "withsynonyms")
        )
        for i, p in enumerate(parts)
    )
    for typ in ("tables", "relationships", "facts", "dimensions", "metrics"):
        m = re.search(typ + r"\(", s)
        if not m:
            continue
        pos = start = m.end()
        q = False
        level = 0
        items = []
        for p in range(pos, len(s)):
            c = s[p]
            if c == "'":
                q = not q
            if q:
                continue
            if level == 0 and c in ",)":
                items.append(s[start:p])
                if c == ")":
                    break
                start = p + 1
            if c == "(":
                level += 1
            if c == ")":
                level -= 1
        s = s[:pos] + ",".join(sorted(items)) + s[p:]
    return s


def readback():
    assert __debug__
    t = Target("PROD", "R0002")
    m = load("candidate")
    g = load("original-build-graph")
    assert (
        digest(m) == "e8c20cf91fcb9993e4927b9df08f3ff99b648419f9ec79b96478d1c7cccf3d85"
        and digest(g)
        == "744ece590ed2bede1e0ff89ed9611f3d1f932e6d76a4c8ab55caac5417034f1c"
    )
    assert (
        m["commit"] == g["commit"]
        and digest(g["commit"])
        == "f48b71e2a0341b0fc30483c72aae5d157dd7c198b8716397d83677a0aebc21d2"
    )
    owner = "OILGAS_RELEASE_OWNER"
    validator = "OILGAS_VALIDATOR"
    custody = load("lock15f")
    assert (
        digest(custody)
        == "f0f7a0b499f755e9d0b43cb74f558f4e6a1bc0d5a9e9b4a8be31cdcc9a5bbd90"
    )
    assert not any("R0002" in x[2] for x in custody["builder"])
    old = load("custody15a", RUN)
    objects = {
        n: k for p, k, n in old["PROD_DEPLOY"] if p == "OWNERSHIP" and "R0002" in n
    }
    assert len(objects) == 96 and all(
        ["OWNERSHIP", k, n] in custody["protected"] for n, k in objects.items()
    )
    assert set(objects) == set(custody["transfers"]) | set(load("handover15b", RUN))
    assert len(custody["denials"]) == 12 and all(
        code in (2003, 2043) and q for code, q in custody["denials"].values()
    )
    stage = load("stageindependent15f")
    assert (
        stage["restored"]
        and custody["protected"] == stage["effective"][owner]
        and custody["builder"] == stage["effective"]["OILGAS_PROD_DEPLOY"]
    )
    pins = load("deployed")["versions"]
    upload = load("snapshot-proof")
    for folder, field in (("source", "inputs"), ("rendered", "rendered")):
        for receipt in (upload, custody, stage):
            assert receipt[folder]["hash"] == digest(m[field]) and receipt[folder][
                "n"
            ] == len(m[field])
            assert len(set(receipt[folder]["queries"])) == len(m[field])
        assert not set(stage[folder]["queries"]) & set(custody[folder]["queries"])
    for rel, h in m["rendered"].items():
        assert sha(BUNDLE / "rendered" / rel) == h
    # Replay the exact sealed commit even after the source branch advances.
    commit = m["commit"]
    checkout = ROOT.parent
    with tempfile.TemporaryDirectory() as tmp:
        if subprocess.run(
            ["git", "cat-file", "-e", commit + "^{commit}"],
            cwd=checkout,
            stderr=subprocess.DEVNULL,
        ).returncode:
            # Original sealed receipts predate the catalog redaction. Never import
            # their unredacted ancestry into the active Git repository.
            bundle = checkout / ".local/git-migration/original.bundle"
            checkout = Path(tmp) / "archive.git"
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--bare",
                    "--single-branch",
                    "-b",
                    "main",
                    "--no-tags",
                    str(bundle.resolve(strict=True)),
                    str(checkout),
                ],
                check=True,
            )
        archive = subprocess.check_output(
            [
                "git",
                "-c",
                "core.autocrlf=false",
                "archive",
                "--format=tar",
                commit,
                "oilgas_pipeline",
            ],
            cwd=checkout,
        )
    with (
        tarfile.open(fileobj=io.BytesIO(archive)) as store,
        tempfile.TemporaryDirectory() as folder,
    ):
        for rel, h in m["inputs"].items():
            body = store.extractfile("oilgas_pipeline/" + rel).read()
            assert hashlib.sha256(body).hexdigest() == h, rel
            if rel.startswith("dbt/models/semantic/"):
                dest = Path(folder) / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
        sv = views(t, source=folder)
        assert len(sv) == 18
    frozen = load("sourcefreeze15b", RUN)
    metadata = load("snapshot15fa", RUN)
    assert (
        sha(OUTPUT / "snapshots" / (m["source"] + ".json"))
        == frozen["record"]["local"]
        == m["source"]
    )
    assert (
        frozen["record"]["metadata"] == digest(metadata)
        and len(frozen["record"]["relations"]) == 66
    )
    assert set(frozen["record"]["access"]) == {
        "OILGAS_PROD_DEPLOY",
        "OILGAS_DATA_LOADER",
    }
    approval = load("owner-R0002-b", RUN)
    assert (
        digest(approval)
        == "f01b6bc7d0aa8154876825c4decd566db0c4a79c9de41f426d866cb3a5521abf"
    )
    corpus = load("DEVR0002-corpus", RUN)
    assert m["corpus"] == approval["corpus"] == digest(corpus)
    assert {k: v[0] for k, v in stage["originals"].items()} == {
        v["doc"]: v["content_hash"] for v in corpus
    }
    dbt = load("build15/manifest", RUN)
    jobs = inventory(RUN / "build15", "prod", t.release)
    assert digest(jobs) == g["build"]
    known = load("definitions15a", RUN)["ddl"]
    for view in sv.values():
        assert norm(view["ddl"]) == norm(known[view["name"]]["sql"]), view["name"]
    rel = {
        k: obj["relation"].upper() if obj["relation"] else k
        for k, obj in jobs["nodes"].items()
    }
    edges = {}
    defs = {}
    for k, obj in jobs["nodes"].items():
        f = rel[k]
        edges[f] = sorted({rel[d] for d in obj["dependencies"]})
        if k.startswith("source."):
            if f.startswith("OILGAS_BRONZE."):
                assert f in frozen["record"]["relations"]
                defs[f] = frozen["record"]["local"]
            else:
                assert f in (
                    t.db + ".KNOWLEDGE.APPROVED_REVISIONS",
                    t.db + ".KNOWLEDGE.REFERENCE_CHUNKS",
                )
                defs[f] = digest(corpus)
            continue
        node = dbt["nodes"][k]
        src = "dbt/" + node["original_file_path"].replace(chr(92), "/")
        defs[f] = m["inputs"][src]
        if objects.get(f) == "VIEW":
            body = known[f]["sql"]
            assert (
                body.split(") as (", 1)[1].split(")\n/*", 1)[0].strip()
                == node["compiled_code"].strip()
            ), f
    for f, v in stage["pins"].items():
        name = t.ai + "." + f
        assert v["version"] == pins[f]
        path = "agents/" + f.lower() + "/agent_spec.yaml"
        spec = v["yaml"]
        assert yaml.safe_load((BUNDLE / "rendered" / path).read_bytes()) == spec
        defs[name] = sha(BUNDLE / "rendered" / path)
        refs = set()
        for resource in spec["tool_resources"].values():
            refs.update(a["name"] for a in resource.get("subagents", []))
            refs.update(
                resource[n]
                for n in ("agent_name", "semantic_view", "search_service", "identifier")
                if n in resource
            )
        edges[name] = sorted(refs)
        for relpath in sorted(m["inputs"]):
            if relpath.endswith("/SKILL.md"):
                code = relpath.split("/")[-2]
                if skill(code) in spec["instructions"]["orchestration"]:
                    edges[name].append("skill/" + code)
                    edges["skill/" + code] = []
                    defs["skill/" + code] = m["inputs"][relpath]
    for key, h in (
        ("retrieval-policy", m["inputs"]["ai/knowledge/retrieval_policies.yaml"]),
        (t.ai + ".ORIGINALS", digest(corpus)),
    ):
        edges[key] = []
        defs[key] = h
    for path in m["rendered"]:
        if not path.startswith(("tools/", "search/")):
            continue
        name = t.ai + "." + Path(path).stem.upper()
        (live,) = [v for n, v in known.items() if n.split("(")[0] == name]
        body = live["sql"]
        deps = sorted(
            set(re.findall(r"OILGAS_[A-Z_]+[.][A-Z0-9_]+[.][A-Z0-9_]+", body.upper()))
            - {name}
        )
        file = BUNDLE / "rendered" / path
        defs[name] = sha(file)
        if path.startswith("search/"):
            assert file.read_text().split("AS SELECT", 1)[1].strip().rstrip(
                ";"
            ) == re.split("as select", body, maxsplit=1, flags=re.I)[1].strip().rstrip(
                ";"
            )
            deps += ["retrieval-policy", t.ai + ".ORIGINALS"]
        else:
            assert (
                re.split(r"\sAS\s+'", body, maxsplit=1)[1]
                .strip()
                .rstrip(";")[:-1]
                .replace("''", "'")
                .strip()
                == file.read_text().split("$$")[1].strip()
            )
        edges[name] = deps
    assert defs == g["definitions"], set(defs) ^ set(g["definitions"])
    assert edges == g["dependencies"], [
        k for k in edges if edges[k] != g["dependencies"].get(k)
    ]
    print(
        "Reconstructed",
        len(defs),
        "nodes,",
        sum(map(len, edges.values())),
        "edges,",
        len(pins),
        "versions and",
        len(sv),
        "semantic definitions",
    )
    parts = {}
    for i in range(36):
        data = load("part15f-" + str(i))
        left, right = data[owner], data[validator]
        assert left["query"] != right["query"]
        for v in (left, right):
            assert digest([v["table"], v["schema"], v["partitions"]]) == v["identity"]
            assert sum(int(row[1]) for row in v["partitions"]) == v["count"]
        assert left["identity"] == right["identity"]
        parts[left["table"]] = left["identity"]
    assert set(parts) == {n for n, k in objects.items() if k == "TABLE"}
    print("Identical independent fingerprints", len(parts))
    return g, stage, known, edges, defs, parts


def verified():
    g, stage, known, edges, defs, parts = readback()
    from ai.ci.render import read
    from ai.evals.evaluate import equivalent
    from ai.evals.runtime import typed
    import duckdb

    x = load("independent15f")
    assert x["restored"] and x["effective"] == stage["effective"]
    assert all(
        x["grants"][k]["grants"] == v["grants"] for k, v in stage["grants"].items()
    )
    assert all(x[k] == stage[k] for k in ("pins", "source", "rendered", "originals"))
    m = load("candidate")
    t = Target("PROD", m["release"])
    auth = load("owner-R0002-b", RUN)
    expected_versions = load("deployed")["versions"]

    def acl(r):
        return digest(
            [r["effective"], {k: v["grants"] for k, v in r["grants"].items()}]
        )

    def files(r):
        return dict(
            stage=load("lock15f")["stage"],
            source=r["source"]["hash"],
            rendered=r["rendered"]["hash"],
        )

    rel_policy = "ai/knowledge/retrieval_policies.yaml"
    policy = m["inputs"][rel_policy]
    assert (
        hashlib.sha256(
            (ROOT / rel_policy).read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        == policy
    )
    expected_ddl = {}
    actual_ddl = {}
    versions = {}
    models = {}
    assert len(x["ddl"]) == 94 and set(known) - set(x["ddl"]) == {
        t.ai + ".GET_REPORT_EVIDENCE(VARCHAR)"
    }
    for name, receipt in x["ddl"].items():
        assert receipt["query"] and not re.search(
            r"\bOILGAS_\w+_DEV\b|_R0001\b", receipt["sql"], re.I
        )
        if known[name]["kind"] == "CORTEX_AGENT":
            key = name.split(".")[-1]
            expected_ddl[name] = digest(
                yaml.safe_load(
                    (
                        BUNDLE / "rendered/agents" / key.lower() / "agent_spec.yaml"
                    ).read_bytes()
                )
            )
            body = yaml.safe_load(receipt["sql"].split("$$")[1])
            actual_ddl[name] = digest(body)
            assert body == x["pins"][key]["yaml"]
            models[key] = body["models"]["orchestration"]
            versions[key] = dict(
                version=x["pins"][key]["version"],
                default=x["pins"][key]["version"],
                spec=defs[name],
            )
        else:
            expected_ddl[name] = hashlib.sha256(known[name]["sql"].encode()).hexdigest()
            actual_ddl[name] = hashlib.sha256(receipt["sql"].encode()).hexdigest()
    assert actual_ddl == expected_ddl
    terms = sorted(
        tuple(
            str(entry[key])
            for key in (
                "term_id",
                "logical_resource_id",
                "field",
                "grain",
                "units",
                "revision",
            )
        )
        for entry in auth["terms"].values()
    )
    assert len(terms) == 11 and digest(terms) == x["terms"]["hash"]
    for scope, (service, rel, attrs) in read("search/service_registry.yaml").items():
        (state,) = x["search"][t.ai + "." + service]["state"]
        assert (
            state["name"] == service
            and state["serving_state"] == "ACTIVE"
            and state["warehouse"] == "OILGAS_PROD_INDEX_WH"
        )
        assert (
            set(attrs) == set(state["attribute_columns"].split(","))
            and state["embedding_model"] == "snowflake-arctic-embed-m-v1.5"
        )
    with duckdb.connect(
        str(ROOT.parent / "oilgas_output/state/v3_final.duckdb"), read_only=True
    ) as db:
        truth = read("evals/ground_truth.yaml")
        assert len(truth) == 14 and set(truth) == set(x["truth"]) == set(
            x["references"]
        )
        for k, ref in truth.items():
            unit, rows = x["truth"][k]
            expected_rows = [
                [typed(v) for v in r] for r in db.execute(ref[4]).fetchall()
            ]
            assert unit == ref[2] and equivalent(expected_rows, rows), k
            assert (
                digest(rows) == x["references"][k]["rows"]
                and x["references"][k]["query"]
            )
    stage1 = load("lock15f")
    expected_parts = {}
    for i in range(36):
        left = load("part15f-" + str(i))["OILGAS_RELEASE_OWNER"]
        expected_parts[left["table"]] = left["identity"]
    expected = dict(
        versions=expected_versions,
        stage=files(stage1),
        grants=acl(stage),
        ddl=expected_ddl,
        model={k: "claude-sonnet-4-6" for k in expected_versions},
        policies=dict(retrieval=policy, curated=expected_parts),
        documents=sorted(z["content_hash"] for z in load("DEVR0002-corpus", RUN)),
        bindings=digest(terms),
    )
    obs = dict(
        versions=versions,
        stage=files(x),
        grants=acl(x),
        ddl=actual_ddl,
        model=models,
        policies=dict(retrieval=defs["retrieval-policy"], curated=parts),
        documents=sorted(z[0] for z in x["originals"].values()),
        bindings=x["terms"]["hash"],
        definitions=defs,
        dependencies=edges,
        build=digest(inventory(RUN / "build15", "prod", t.release)),
        graph=digest(g),
        search=x["search"],
    )
    item = definition(g, obs, expected)
    assert item["dependencies"] == validate_observed(g, obs, expected)
    print(
        "Independent deployed DDL",
        len(actual_ddl),
        "references",
        len(truth),
        "validated digest",
        digest(item),
    )
    return g, obs, expected, item


if __name__ == "__main__":
    verified()
