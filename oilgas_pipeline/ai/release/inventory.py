"""Resolve the dbt portion of a candidate from completed artifacts, including tests and seeds."""

import json
from pathlib import Path
from ai.release.snapshot import digest, sha
from ai.ci.targets import verify


def inventory(path, target, release):
    root = Path(path)
    manifest = json.loads((root / "manifest.json").read_bytes())
    results = json.loads((root / "run_results.json").read_bytes())
    if results["metadata"]["invocation_id"] != manifest["metadata"]["invocation_id"]:
        raise ValueError("different dbt invocations")
    verify(manifest, target, "_" + release)
    args = results.get("args", {})
    if (
        args.get("target") != target
        or args.get("vars", {}).get("release_id") != release
        or args.get("which") != "build"
    ):
        raise ValueError("dbt invocation scope")
    executed = {}
    for x in results["results"]:
        key = x["unique_id"]
        if key in executed or x["status"] not in {"success", "pass"}:
            raise ValueError("duplicate or failed node")
        executed[key] = x["status"]
    nodes = {}

    def visit(key, path):
        if key in path:
            raise ValueError("cycle")
        if key in nodes:
            return
        if key.startswith("source."):
            src = manifest["sources"][key]
            nodes[key] = {"relation": src["relation_name"], "dependencies": []}
            return
        if key not in executed:
            raise ValueError("missing dependency " + key)
        obj = manifest["nodes"][key]
        deps = [] if obj["resource_type"] == "seed" else obj["depends_on"]["nodes"]
        for dep in deps:
            visit(dep, path | {key})
        nodes[key] = {
            "relation": obj["relation_name"],
            "source": obj["checksum"],
            "compiled": digest(obj.get("compiled_code")),
            "dependencies": deps,
            "status": executed[key],
        }

    for key in executed:
        visit(key, set())
    if not any(key.startswith("test.") for key in executed):
        raise ValueError("missing tests")
    return {
        "manifest": sha(root / "manifest.json"),
        "results": sha(root / "run_results.json"),
        "dbt": manifest["metadata"]["dbt_version"],
        "nodes": nodes,
        "vars": args["vars"],
    }
