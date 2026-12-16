"""Deterministic candidate packaging. Staging artifacts confer no serving authority."""

from datetime import date
from hashlib import sha1, sha256
import argparse
import json
from pathlib import Path
import re
import subprocess
import yaml
import jsonschema

from ai.ci.render import AI, render
from ai.ci.semantic import Target, ROOT, JINJA, views
from ai.mcp.contracts import managed
from ai.release.snapshot import digest, sha, canonical


def sha_bytes(data):
    return sha256(data).hexdigest()


def sources():
    files = {}
    for folder in [
        "dbt/models",
        "dbt/seeds",
        "dbt/macros",
        "dbt/tests",
        "ai",
        "oilgas",
    ]:
        for path in sorted((ROOT / folder).rglob("*")):
            if not path.is_file() or path.suffix not in {
                ".py",
                ".md",
                ".sql",
                ".yaml",
                ".yml",
                ".json",
                ".jsonl",
                ".csv",
                ".j2",
            }:
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel.startswith(
                ("ai/evals/", "ai/control_plane/", "ai/bootstrap/", "ai/PROBES")
            ):
                continue
            if (
                path.is_symlink()
                or not path.resolve().is_relative_to(ROOT)
                or not re.fullmatch(r"[A-Za-z0-9_./-]+", rel)
            ):
                raise ValueError("unsafe path")
            files[rel] = sha(path)
    for name in (
        "dbt/package-lock.yml",
        "dbt/packages.yml",
        "dbt/profiles.yml",
        "dbt/dbt_project.yml",
        "requirements.txt",
        "requirements.lock",
        "load_snowflake.py",
        "schema_design/results/keys.json",
    ):
        files[name] = sha(ROOT / name)
    return files


def checkout(commit):
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("exact Git SHA required")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT.parent).decode().strip()

    if git("rev-parse", "HEAD") != commit or git(
        "status", "--porcelain", "--untracked-files=normal"
    ):
        raise ValueError("clean exact checkout required")
    git("merge-base", "--is-ancestor", commit, "refs/remotes/origin/main")
    # One tree walk, not hundreds of git-show processes. Only ordinary files
    # are admissible. Hash raw bytes including LF/CRLF using Git blob framing.
    tracked = {}
    for record in git("ls-tree", "-rz", commit, "--", "oilgas_pipeline").split("\0"):
        if not record:
            continue
        header, path = record.split("\t", 1)
        mode, kind, oid = header.split()
        if mode in {"100644", "100755"} and kind == "blob":
            tracked[path] = oid
    for rel, expected in sources().items():
        path = "oilgas_pipeline/" + rel
        data = (ROOT / rel).read_bytes()
        obj = sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False)
        if tracked.get(path) != obj.hexdigest() or sha_bytes(data) != expected:
            raise ValueError("unmatched source " + path)


def template(name, **attrs):
    return JINJA.from_string((AI / name).read_text(encoding="utf8")).render(**attrs)


def bootstrap(target, origin):
    if not re.fullmatch(r"https://github\.com/[\w-]+/[\w.-]+\.git", origin):
        raise ValueError("scoped origin required")
    schemas = [target.schema(s) for s in ("AI", "MART", "KNOWLEDGE")]
    schemas.extend(
        f"OILGAS_SILVER_{target.env}.{s}_{target.release}"
        for s in (
            "VOLVE",
            "FRACFOCUS",
            "HFTS2",
            "NLOG",
            "RIG_OPERATIONS",
            "DOCUMENTS",
            "CONTROL",
        )
    )
    role = "OILGAS_DEV_CI" if target.env == "DEV" else "OILGAS_PROD_DEPLOY"
    bronze = {
        s["schema"]: [x["name"] for x in s["tables"]]
        for s in yaml.safe_load(
            (ROOT / "dbt/models/sources.yml").read_text(encoding="utf8")
        )["sources"]
    }
    if not all(
        re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
        for schema, rels in bronze.items()
        for name in [schema, *rels]
    ):
        raise ValueError("source identifier")
    return [
        template(
            "bootstrap/" + name + ".sql",
            env=target.env,
            db=target.db,
            rid=target.release,
            role=role,
            schemas=schemas,
            bronze=bronze,
            origin=origin,
        )
        for name in ("01_account", "00_git", "candidate")
    ]


def pin(target, name, before, after):
    added = set(after) - set(before)
    if not re.fullmatch("[A-Z_0-9]+", name) or len(added) != 1:
        raise ValueError("unable to resolve version")
    v = added.pop()
    if v == "VERSION$1" or not re.fullmatch(r"VERSION\$[1-9]\d*", v):
        raise ValueError("LIVE resolution edge")
    fqn = target.ai + "." + name
    return (
        f"ALTER AGENT {fqn} SET DEFAULT_VERSION = '{v}';",
        template("release/eval.sql", fqn=fqn, version=v),
    )


def graph(target, files, selected):
    edges = {}
    for view in selected.values():
        edges[view["name"]] = view["depends"]
    for path, body in files.items():
        if path.endswith("agent_spec.yaml"):
            spec = yaml.safe_load(body)
            node = target.ai + "." + path.split("/")[1].upper()
            deps = set()
            for r in spec["tool_resources"].values():
                deps.update(x["name"] for x in r.get("subagents", []))
                deps.update(
                    r[k]
                    for k in (
                        "agent_name",
                        "semantic_view",
                        "search_service",
                        "identifier",
                    )
                    if k in r
                )
            edges[node] = sorted(deps)
        elif path.startswith(("tools/", "search/")):
            node = target.ai + "." + Path(path).stem.upper()
            edges[node] = sorted(set(re.findall(r"OILGAS_\w+\.\w+\.\w+", body.upper())))
            edges[node] = [n for n in edges[node] if n != node]
            metadata = target.db + ".INFORMATION_SCHEMA.SEMANTIC_METRICS"
            if metadata in edges[node]:
                # Metadata resolves to the sealed views themselves. INFORMATION_SCHEMA
                # is caller filtered and is never granted, transferred or snapshotted.
                from ai.ci.render import custom, read

                code = "check_metric_coverage"
                if (
                    node != target.ai + "." + code.upper()
                    or edges[node] != [metadata]
                    or body.strip()
                    != custom(target, code, read("tools/registry.yaml")[code]).strip()
                    or "execute as caller" not in body.lower()
                    or f"semantic_view_schema='{target.ai.split('.')[-1]}'" not in body
                    or "semantic_view_name=upper(:view_name)" not in body
                    or not selected
                ):
                    raise ValueError("unscoped semantic metadata")
                edges[node] = sorted(v["name"] for v in selected.values())
    if target.ai + ".ORIGINALS" in {d for deps in edges.values() for d in deps}:
        edges[target.ai + ".ORIGINALS"] = []
    for names in edges.values():
        for n in names:
            if n not in edges and not n.startswith(
                (target.schema("MART") + ".", target.schema("KNOWLEDGE") + ".")
            ):
                raise ValueError("missing release dependency " + n)
    return edges


def package(
    target,
    snapshot,
    as_of,
    *,
    commit=None,
    corpus=None,
    mode="dbt",
    version=None,
    thin=True,
):
    from ai.knowledge.succession import REPLACEMENTS, contract, ontology

    signed = not thin and int(target.release[1:]) > 8
    governed = not thin and (target.release in REPLACEMENTS or signed)
    if mode not in ("manual", "sql", "dbt") or (
        mode != "dbt" and (target.env != "DEV" or not (thin or governed))
    ):
        raise ValueError("SQL comparison requires DEV scope")
    if not re.fullmatch("[a-f0-9]{64}", snapshot) or (
        not thin and not re.fullmatch("[a-f0-9]{64}", corpus or "")
    ):
        raise ValueError("snapshot digest")
    if thin and corpus is not None:
        raise ValueError("corpus requires full scope")
    if commit is not None:
        checkout(commit)
    if date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError("as_of")
    rid = target.release
    mapping = None
    if signed:
        from ai.knowledge.authorization import from_environment
        from ai.orchestration.capabilities import build

        review, policy = from_environment(
            target, source=snapshot, as_of=as_of, commit=commit, corpus=corpus
        )
        mapping = review["ontology"]
        capabilities = build(target, source=ROOT)
    elif governed:
        policy = contract(target, snapshot, corpus, as_of)
    files = render(target, thin=thin, native_skills=governed, ontology=mapping)
    if governed:
        files["knowledge/authorization.json"] = canonical(policy).decode()
        files["knowledge/ontology.json"] = canonical(
            mapping or ontology(target)
        ).decode()
        if signed:
            files["knowledge/capabilities.json"] = canonical(capabilities).decode()
        if rid == "R0008":
            for path in list(files):
                if path == "agents/master_orchestrator/agent_spec.yaml":
                    spec = yaml.safe_load(files[path])
                    spec["instructions"]["response"] += (
                        " Label each hypothesis separately from the measured evidence."
                    )
                    files[path] = yaml.safe_dump(
                        spec, sort_keys=False, allow_unicode=True
                    )
    selected = {
        k: v for k, v in views(target).items() if not thin or k in ("SV01", "SV06")
    }
    inputs = sources()
    edges = graph(target, files, selected)
    config = {
        "release_id": rid,
        "source_snapshot": snapshot,
        "as_of": as_of,
        "enable_corpus": not thin,
    }
    if signed:
        config.update(
            review_digest=policy["authority"],
            approved_terms=[t["term_id"] for t in mapping["terms"]],
            capability_digest=digest(capabilities),
            native_dbt_version=version,
        )
    if commit:
        files["snapshot.sql"] = template(
            "release/snapshot.sql",
            db=target.db,
            rid=rid,
            sha=commit,
            files=", ".join("'" + f + "'" for f in sorted(inputs)),
        )
    if mode != "dbt":
        for key, v in selected.items():
            files["semantic/" + key + ".sql"] = v["ddl"] + ";"
    if mode == "dbt" or governed:
        select = ["+volve_production_monthly_sv", "+frac_job_sv"] if thin else []
        files["dbt-args.json"] = json.dumps(
            ["build", "--target", target.env.lower(), "--vars", json.dumps(config)]
            + (["--select", *select] if thin else [])
        )
        if version:
            if not re.fullmatch(r"\d+\.\d+\.\d+", version):
                raise ValueError("runtime version")
            files["dbt.sql"] = template(
                "release/dbt.sql",
                db=target.db,
                rid=rid,
                env=target.env.lower(),
                version=version,
                args=" ".join(
                    [
                        "build",
                        "--target",
                        target.env.lower(),
                        "--vars",
                        "'" + json.dumps(config, separators=(",", ":")) + "'",
                    ]
                    + (["--select", *select] if thin else [])
                ).replace("'", "''"),
            )
    for path, body in list(files.items()):
        if path.endswith("agent_spec.yaml"):
            folder = path.split("/")[1]
            if "$$" in body:
                raise ValueError("delimiter")
            files["deploy/" + folder + ".sql"] = template(
                "release/deploy.sql",
                db=target.db,
                rid=rid,
                folder=folder,
                fqn=target.ai + "." + folder.upper(),
                specification=body,
            )
    if target.env == "DEV":
        files["lab/managed.sql"] = managed(target)
    manifest = {
        "release": rid,
        "environment": target.env,
        "commit": commit,
        "mode": mode,
        "source": snapshot,
        "corpus": corpus,
        "config": config,
        "inputs": inputs,
        "graph": edges,
        "state": "PREVIEW" if not commit else "PACKAGED",
        "rendered": {f: sha_bytes(data.encode()) for f, data in files.items()},
    }
    jsonschema.validate(
        manifest, json.loads((AI / "schemas/release.schema.json").read_bytes())
    )
    return files, manifest


def verify(directory, expected):
    observed = {
        p.relative_to(directory).as_posix(): sha(p)
        for p in directory.rglob("*")
        if p.is_file() and not p.is_symlink()
    }
    if any(p.is_symlink() for p in directory.rglob("*")) or observed != expected:
        raise ValueError("missing, extra or modified bytes")


def write_bundle(directory, files, manifest):
    if {k: sha_bytes(body.encode()) for k, body in files.items()} != manifest[
        "rendered"
    ]:
        raise ValueError("modified candidate")
    if any(
        not re.fullmatch(r"[A-Za-z0-9_-][\w.-]*(?:/[\w-][\w.-]*)*", rel, re.ASCII)
        for rel in files
    ):
        raise ValueError("unsafe candidate output path")
    directory.mkdir(parents=True, exist_ok=False)
    for rel, body in files.items():
        path = directory / "rendered" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode())
    verify(directory / "rendered", manifest["rendered"])
    if "knowledge/authorization.json" in files:
        from ai.release.archive import freeze

        freeze(directory, manifest)
    (directory / "candidate.json").write_bytes(canonical(manifest))
    return digest(manifest)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("release")
    ap.add_argument("snapshot")
    ap.add_argument("as_of")
    ap.add_argument("--env", choices=["DEV", "PROD"], default="DEV")
    ap.add_argument("--mode", choices=["manual", "sql", "dbt"], default="dbt")
    ap.add_argument("--commit")
    ap.add_argument("--corpus")
    ap.add_argument("--native-version")
    args = ap.parse_args()
    t = Target(args.env, args.release)
    f, m = package(
        t,
        args.snapshot,
        args.as_of,
        commit=args.commit,
        corpus=args.corpus,
        mode=args.mode,
        version=args.native_version,
        thin=not args.corpus,
    )
    print(
        m["state"],
        write_bundle(ROOT / "reports" / args.env / args.release / args.mode, f, m),
    )
