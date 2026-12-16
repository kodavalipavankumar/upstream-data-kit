"""Join a full release to dbt's resolved lineage. Parsing never proves execution."""

from graphlib import TopologicalSorter, CycleError
import argparse
import json
from pathlib import Path
import re
import yaml

from ai.ci.render import read, skill
from ai.ci.semantic import Target, views, ROOT
from ai.ci.targets import verify
from ai.release.package import package, sha_bytes
from ai.release.snapshot import digest
from ai.release.inventory import inventory

CORE = {
    "VOLVE_AGENT",
    "FRACFOCUS_AGENT",
    "HFTS2_AGENT",
    "CROSS_DOMAIN_AGENT",
    "DOCUMENTS_AGENT",
    "KNOWLEDGE_AGENT",
}
ROOT_AGENT = "MASTER_ORCHESTRATOR"


def order(edges):
    missing = {x for values in edges.values() for x in values} - edges.keys()
    if missing:
        raise ValueError("unresolved dependencies " + repr(sorted(missing)))
    try:
        return list(
            TopologicalSorter(
                {k: sorted(v) for k, v in sorted(edges.items())}
            ).static_order()
        )
    except CycleError as error:
        raise ValueError("dependency cycle") from error


def resolve(files, manifest, dbt, executed=None):
    """Use trusted package inputs, never infer an approved table from a name prefix."""
    t = Target(manifest["environment"], manifest["release"])
    if not manifest["config"]["enable_corpus"] or not manifest["corpus"]:
        raise ValueError("thin candidate")
    expected, base = package(
        t,
        manifest["source"],
        manifest["config"]["as_of"],
        thin=False,
        corpus=manifest["corpus"],
        mode=manifest["mode"],
    )
    if (
        any(files.get(k) != v for k, v in expected.items())
        or files.keys() - expected.keys() - {"dbt.sql", "snapshot.sql"}
        or {p: sha_bytes(b.encode()) for p, b in files.items()} != manifest["rendered"]
        or any(manifest[k] != base[k] for k in ("graph", "config", "inputs", "mode"))
    ):
        raise ValueError("noncanonical candidate")
    verify(dbt, t.env.lower(), "_" + t.release)
    raw = dbt["nodes"]
    if executed is not None:
        if manifest["state"] != "PACKAGED" or not manifest["commit"]:
            raise ValueError("execution requires a committed candidate")
        if executed["vars"] != manifest["config"]:
            raise ValueError("snapshot or configuration mismatch")
        if set(raw) != {k for k in executed["nodes"] if not k.startswith("source.")}:
            raise ValueError("incomplete build or tests")
    edges, hashes, names = {}, {}, {}
    for key, n in {**dbt["sources"], **raw}.items():
        typ = n["resource_type"]
        name = key if typ == "test" else n["relation_name"].upper()
        if name in edges:
            raise ValueError("duplicate relation " + name)
        names[key] = name
        edges[name] = []
        if typ == "source":
            review = n["source_name"] == "review"
            if review and name not in {
                t.db + ".KNOWLEDGE.APPROVED_REVISIONS",
                t.db + ".KNOWLEDGE.REFERENCE_CHUNKS",
            }:
                raise ValueError("foreign review")
            if not review and not name.startswith("OILGAS_BRONZE."):
                raise ValueError("foreign input")
            hashes[name] = manifest["corpus" if review else "source"]
        else:
            path = "dbt/" + n["original_file_path"].replace("\\", "/")
            hashes[name] = manifest["inputs"][path]
            source = (ROOT / path).read_text(encoding="utf8").strip()
            if (
                path.endswith(".sql")
                and source != n["raw_code"].replace("\r\n", "\n").strip()
            ):
                raise ValueError("dbt source drift " + path)
            if (
                typ == "seed"
                and sha_bytes(source.encode()) != n["checksum"]["checksum"]
            ):
                raise ValueError("seed drift " + path)
            if (
                typ != "test"
                and name != ".".join([n["database"], n["schema"], n["alias"]]).upper()
            ):
                raise ValueError("relation mismatch")
    if {
        k
        for k in manifest["inputs"]
        if k.startswith(("dbt/models/", "dbt/seeds/", "dbt/tests/"))
        and k.endswith((".sql", ".csv"))
    } - {"dbt/" + n["original_file_path"].replace("\\", "/") for n in raw.values()}:
        raise ValueError("missing dbt input")
    for key, n in raw.items():
        edges[names[key]] = sorted({names[d] for d in n["depends_on"].get("nodes", [])})
    sv = {v["name"] for v in views(t).values()}
    for key, deps in manifest["graph"].items():
        if key in sv:
            if key not in edges or set(edges[key]) != set(deps):
                raise ValueError("semantic lineage " + key)
        elif key in edges:
            raise ValueError("duplicate object")
        else:
            edges[key] = list(deps)
    originals = t.ai + ".ORIGINALS"
    hashes[originals] = manifest["corpus"]
    hashes["retrieval-policy"] = manifest["inputs"][
        "ai/knowledge/retrieval_policies.yaml"
    ]
    edges["retrieval-policy"] = []
    agents, linked = set(), set()
    skills = {
        k.split("/")[-2]: h
        for k, h in manifest["inputs"].items()
        if k.endswith("/SKILL.md")
    }
    for path, body in sorted(files.items()):
        if path.startswith(("tools/", "search/")):
            key = t.ai + "." + Path(path).stem.upper()
            hashes[key] = manifest["rendered"][path]
            if path.startswith("search/"):
                edges[key].extend(["retrieval-policy", originals])
        if path.endswith("/agent_spec.yaml"):
            name = path.split("/")[1].upper()
            agents.add(name)
            key = t.ai + "." + name
            spec = yaml.safe_load(body)
            hashes[key] = manifest["rendered"][path]
            native = {}
            for entry in spec.get("skills", []):
                code = entry["name"]
                path = f"skills/{code}/SKILL.md"
                location = f"@{t.db}.OPS.SEALED_{t.release}/rendered/skills/{code}"
                if (
                    code in native
                    or code not in skills
                    or entry["source"] != {"type": "STAGE", "path": location}
                    or manifest["rendered"].get(path) != skills[code]
                ):
                    raise ValueError("unverified native skill")
                native[code] = location
            for code, h in skills.items():
                if (
                    code in native
                    or skill(code) in spec["instructions"]["orchestration"]
                ):
                    node = "skill/" + code
                    hashes[node] = h
                    edges[node] = []
                    edges[key].append(node)
            if name == ROOT_AGENT:
                linked = {
                    a["name"]
                    for a in spec["tool_resources"]["specialists"]["subagents"]
                }
    wanted = CORE | {ROOT_AGENT}
    if t.env == "DEV":
        wanted.update({"OILGAS_FLAT", "TOOLSET_AGENT"})
    if agents != wanted or linked != {t.ai + "." + a for a in CORE}:
        raise ValueError("specialist coverage")
    resolved_views = views(t)
    for a in CORE:
        key = t.ai + "." + a
        cfg = read("agents/registry.yaml")[a]
        if not {resolved_views[s]["name"] for s in cfg["views"]} <= set(edges[key]):
            raise ValueError("missing specialist view")
    if "knowledge/authorization.json" in files:
        for rel in ("knowledge/authorization.json", "knowledge/ontology.json"):
            hashes[rel] = manifest["rendered"][rel]
            edges[rel] = []
            edges["retrieval-policy"].append(rel)
        for name in agents - {ROOT_AGENT}:
            edges[t.ai + "." + name].append("retrieval-policy")
    ordered = order(edges)
    if hashes.keys() != edges.keys():
        raise ValueError("unhashed dependency")
    bound = {}
    for k in ordered:
        bound[k] = digest([k, hashes[k], {d: bound[d] for d in edges[k]}])
    return {
        "environment": t.env,
        "release": t.release,
        "agents": sorted(agents),
        "order": ordered,
        "dependencies": edges,
        "definitions": hashes,
        "closure": bound,
        "inputs": digest(manifest["inputs"]),
        "config": manifest["config"],
        "commit": manifest["commit"],
        "corpus": manifest["corpus"],
        "build": None if executed is None else digest(executed),
    }


def validate_observed(graph, observed, expected):
    """Readbacks must originate with the independent validator, never the candidate."""
    if graph["environment"] != "PROD" or not graph["commit"] or not graph["build"]:
        raise ValueError("unexecuted graph")
    if set(graph["agents"]) != CORE | {ROOT_AGENT} or set(
        order(graph["dependencies"])
    ) != set(graph["definitions"]):
        raise ValueError("incomplete production graph")
    t = Target("PROD", graph["release"])
    regenerated = {}
    for key in order(graph["dependencies"]):
        regenerated[key] = digest(
            [
                key,
                graph["definitions"][key],
                {dep: regenerated[dep] for dep in graph["dependencies"][key]},
            ]
        )
    if regenerated != graph["closure"]:
        raise ValueError("altered transitive hash")
    if {
        v
        for v in graph["dependencies"][t.ai + "." + ROOT_AGENT]
        if not v.startswith("skill/")
    } != {t.ai + "." + v for v in CORE}:
        raise ValueError("router dependencies")
    if observed["graph"] != digest(graph) or observed["build"] != graph["build"]:
        raise ValueError("wrong release")
    if set(observed["versions"]) != set(graph["agents"]):
        raise ValueError("version coverage")
    for agent, v in observed["versions"].items():
        key = "OILGAS_GOLD_PROD.AI_" + graph["release"] + "." + agent
        if (
            not re.fullmatch(r"VERSION\$[1-9]\d*", v["version"])
            or v["version"] == "VERSION$1"
            or v["default"] != v["version"]
            or v["spec"] != graph["definitions"][key]
        ):
            raise ValueError("version or specification drift")
    if (
        observed["definitions"] != graph["definitions"]
        or observed["dependencies"] != graph["dependencies"]
    ):
        raise ValueError("dependency drift")
    services = {k for k in graph["definitions"] if k.endswith("_DOC_SEARCH")}
    if (
        len(services) != len(read("search/service_registry.yaml"))
        or set(observed["search"]) != services
        or not all(
            s["corpus"] == graph["corpus"] and s["ready"] is True and s["query_id"]
            for s in observed["search"].values()
        )
    ):
        raise ValueError("search not ready")
    for field in (
        "grants",
        "stage",
        "policies",
        "model",
        "ddl",
        "documents",
        "bindings",
    ):
        if not observed[field] or observed[field] != expected[field]:
            raise ValueError(field + " drift")
    semantic = {v["name"] for v in views(t).values()}
    if not semantic <= set(observed["ddl"]) or any(
        not re.fullmatch("[0-9a-f]{64}", observed["ddl"][k]) for k in semantic
    ):
        raise ValueError("semantic coverage")
    if set(observed["versions"]) != set(expected["versions"]) or any(
        observed["versions"][k]["version"] != expected["versions"][k]
        for k in graph["agents"]
    ):
        raise ValueError("different committed agent version")
    if not all(re.fullmatch("[a-f0-9]{64}", h) for h in observed["documents"]):
        raise ValueError("document inventory")
    return sorted(
        set(graph["closure"].values())
        | set(graph["definitions"].values())
        | set(observed["documents"])
        | {
            digest(observed[k])
            for k in (
                "grants",
                "stage",
                "policies",
                "model",
                "ddl",
                "bindings",
                "versions",
            )
        }
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("dbt", type=Path)
    p.add_argument("--executed", action="store_true")
    args = p.parse_args()
    m = json.loads((args.directory / "candidate.json").read_bytes())
    from ai.release.package import verify

    verify(args.directory / "rendered", m["rendered"])
    files = {
        k: (args.directory / "rendered" / k).read_bytes().decode()
        for k in m["rendered"]
    }
    inv = (
        inventory(args.dbt, m["environment"].lower(), m["release"])
        if args.executed
        else None
    )
    graph = resolve(
        files, m, json.loads((args.dbt / "manifest.json").read_bytes()), inv
    )
    print(json.dumps(graph, sort_keys=True))


if __name__ == "__main__":
    main()
