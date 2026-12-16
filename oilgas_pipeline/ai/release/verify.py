"""Reconstruct a signed deployment and independently check immutable Snowflake objects.

The CLI reads files only by default. Explicit --capture requires distinct owner and
validator sessions and a live validation allowance. Neither the
CLI nor a saved deployment receipt confers serving authority.
"""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re

import yaml

from ai.ci.full import reviewed, verified_queries
from ai.ci.render import read
from ai.ci.semantic import Target, views
from ai.knowledge.authorization import for_manifest, future, validate_glossary
from ai.release.archive import inspect
from ai.release.closure import resolve, validate_observed
from ai.release.delivery import readback
from ai.release.inventory import inventory
from ai.release.package import verify as check_tree
from ai.release.snapshot import canonical, digest
from ops.custody import OWNER, TYPES
from ops.fingerprints import prepare, table_identity


def _json(path):
    if path.is_symlink():
        raise ValueError("linked receipt")
    return json.loads(path.read_bytes())


def receipt(target, graph, deployed, files, documents):
    agents = set(graph["agents"])
    if (
        deployed["closure"] != digest(graph)
        or agents != deployed["pins"].keys()
        or agents != deployed["versions"].keys()
        or deployed["examples"].keys() != verified_queries(target).keys()
        or deployed["documents"].keys() != {r["doc"] for r in documents}
    ):
        raise ValueError("incomplete deployment evidence")
    for name, version in deployed["pins"].items():
        spec = yaml.safe_load(files[f"agents/{name.lower()}/agent_spec.yaml"])
        if not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", version) or deployed[
            "versions"
        ][name]["spec"] != digest(spec):
            raise ValueError("uncommitted or changed version")
    ids = [
        item["query"]
        for field in ("versions", "examples", "documents")
        for item in deployed[field].values()
    ]
    if target.env == "DEV":
        ids.append(deployed["managed"])
    if (
        len(set(ids)) != len(ids)
        or not all(ids)
        or any(
            type(r["rows"]) is not int or r["rows"] < 1
            for r in deployed["examples"].values()
        )
        or any(
            not re.fullmatch("[0-9a-f]{64}", r["result"])
            for r in deployed["documents"].values()
        )
    ):
        raise ValueError("missing or replayed delivery query")


def verify(directory, dbt_path):
    directory, dbt_path = Path(directory), Path(dbt_path)
    manifest = _json(directory / "candidate.json")
    target = Target(manifest["environment"], manifest["release"])
    future(target)
    if (
        manifest["state"] != "PACKAGED"
        or not manifest["commit"]
        or manifest["mode"] != "dbt"
    ):
        raise PermissionError("full committed bundle required")
    review = for_manifest(manifest)
    root = directory / "rendered"
    if root.is_symlink() or (directory / "candidate.json").read_bytes() != canonical(
        manifest
    ):
        raise ValueError("noncanonical bundle")
    check_tree(root, manifest["rendered"])
    inspect(directory, manifest)
    files = {p: (root / p).read_bytes().decode() for p in manifest["rendered"]}
    dbt = _json(dbt_path / "manifest.json")
    built = inventory(dbt_path, target.env.lower(), target.release)
    if _json(directory / "dbt-inventory.json") != built:
        raise ValueError("dbt readback drift")
    graph = resolve(files, manifest, dbt, built)
    if graph != _json(directory / "graph.json"):
        raise ValueError("closure drift")
    deployed = _json(directory / "deployment.json")
    receipt(target, graph, deployed, files, review["documents"])
    return manifest, graph, deployed


def _name(fqn, kind):
    if kind not in ("FUNCTION", "PROCEDURE"):
        return fqn
    contract = read("tools/registry.yaml")[fqn.rsplit(".", 1)[1].lower()]
    return (
        fqn
        + "("
        + ", ".join(
            "FLOAT" if t == "number" else "VARCHAR" for t in contract["args"].values()
        )
        + ")"
    )


def _check_ddl(name, kind, ddl, root, compiled, semantic):
    if (
        not ddl
        or "#UNKNOWN_" in ddl
        or re.search(r"\bOILGAS_(?:SILVER|GOLD)_DEV\b", ddl, re.I)
    ):
        raise ValueError("unreadable, foreign or masked definition")
    short = name.split(".")[-1]
    if kind == "SEMANTIC_VIEW":
        if _normalize(semantic[name]) != _normalize(ddl):
            raise ValueError("semantic definition drift " + name)
    elif kind == "VIEW":
        if (
            compiled[name].strip()
            != ddl.split(") as (", 1)[1].split(")\n/*", 1)[0].strip()
        ):
            raise ValueError("changed dbt view " + name)
    elif kind in {"FUNCTION", "PROCEDURE"}:
        expected = (root / "tools" / (short.lower() + ".sql")).read_text(
            encoding="utf8"
        )
        match = re.fullmatch(r"(.*?)\sAS\s+'((?:[^']|'')*)';?\s*", ddl, re.S | re.I)
        if (
            not match
            or match[2].replace("''", "'").strip() != expected.split("$$")[1].strip()
            or (
                kind == "PROCEDURE"
                and not re.search(r"EXECUTE AS CALLER", match[1], re.I)
            )
        ):
            raise ValueError("tool body or execution identity drift " + name)
    elif kind == "CORTEX_SEARCH_SERVICE":
        expected = (root / "search" / (short + ".sql")).read_text(encoding="utf8")
        if re.split("as select", ddl, 1, flags=re.I)[1].strip().rstrip(
            ";"
        ) != expected.split("AS SELECT", 1)[1].strip().rstrip(";"):
            raise ValueError("search source drift " + name)
    elif kind == "CORTEX_AGENT":
        expected = yaml.safe_load(
            (root / "agents" / short.lower() / "agent_spec.yaml").read_bytes()
        )
        if yaml.safe_load(ddl.split("$$")[1]) != expected:
            raise ValueError("live agent drift " + name)


def _normalize(ddl):
    """Snowflake renders semantic sections in catalog order. Preserve literals and duplicates."""
    pieces = re.split(r"('(?:[^']|'')*')", ddl.strip().rstrip(";"))
    for i in range(0, len(pieces), 2):
        pieces[i] = re.sub(
            r"\s+", "", pieces[i].lower().replace("create or replace", "create")
        ).replace("withsynonyms=", "withsynonyms")
    for i in range(1, len(pieces), 2):
        pieces[i] = re.sub(
            r"(?i)(semantic_view\()(OILGAS_\w+\.\w+\.\w+)",
            lambda m: m[1] + m[2].upper(),
            pieces[i],
        )
    text = "".join(pieces)
    for section in ("tables", "relationships", "facts", "dimensions", "metrics"):
        match = re.search(section + r"\(", text)
        if not match:
            continue
        start = match.end()
        depth, quoted, entries = 0, False, []
        for pos in range(start, len(text)):
            char = text[pos]
            if char == "'":
                quoted = not quoted
            if quoted:
                continue
            if depth == 0 and char in ",)":
                entries.append(text[start:pos])
                if char == ")":
                    break
                start = pos + 1
            depth += int(char == "(") - int(char == ")")
        else:
            raise ValueError("incomplete semantic DDL")
        text = text[: match.end()] + ",".join(sorted(entries)) + text[pos:]
    return text


def _inspect(run, directory, dbt_path, hold, role):
    hold.check()
    if run.role != role:
        raise PermissionError("independent reader required")
    manifest, graph, deployment = verify(directory, dbt_path)
    t = Target(manifest["environment"], manifest["release"])
    if t.env != "PROD":
        raise PermissionError("production evidence required")
    run.sql("use secondary roles none")
    actual, user = run.sql("select current_role(),current_user()").fetchone()
    if actual != role or role == "OILGAS_VALIDATOR" and user != role + "_SVC":
        raise PermissionError("principal mismatch")
    review = for_manifest(manifest)
    docs = reviewed(
        run.cur, t, manifest["corpus"], manifest["config"]["as_of"], manifest=manifest
    )
    rows = run.rows("select * from " + t.schema("KNOWLEDGE") + ".GLOSSARY")
    validate_glossary(rows, review["ontology"])
    sealed = t.db + ".OPS.SEALED_" + t.release
    for prefix, field in (("rendered", "rendered"), ("source", "inputs")):
        hold.check()
        readback(run.cur, "@" + sealed + "/" + prefix, manifest[field])
    total = len(manifest["inputs"]) + len(manifest["rendered"])
    if len(run.rows("list @" + sealed + "/")) != total:
        raise ValueError("untracked sealed entries")
    originals = {r["address"]: r["content_hash"] for r in docs}
    readback(run.cur, "@" + t.ai + ".ORIGINALS", originals)

    dbt = _json(Path(dbt_path) / "manifest.json")
    compiled = {
        n["relation_name"].upper(): n.get("compiled_code")
        for n in dbt["nodes"].values()
        if n["resource_type"] == "model"
    }
    semantic = {v["name"]: v["ddl"] for v in views(t).values()}
    root = Path(directory) / "rendered"
    prepare(run)
    from ops.custody import CONSUMER, VALIDATOR, permissions

    broker_grants = permissions(graph, CONSUMER)
    scopes: dict[str, list[str]]
    ddl, acl, models, pins, tables, queries, scopes = {}, {}, {}, {}, {}, {}, {}
    from ai.release.bronze import observe as observe_bronze

    bronze, identifiers = observe_bronze(run, graph, hold)
    queries.update(identifiers)
    for fqn, kind in sorted({**graph["inventory"], sealed: "STAGE"}.items()):
        hold.check()
        name = _name(fqn, kind)
        grants = run.rows("show grants on " + TYPES[kind] + " " + name)
        acl[fqn] = sorted(
            (r["grantee_name"], r["privilege"], str(r["grant_option"])) for r in grants
        )
        if [user for user, priv, _ in acl[fqn] if priv == "OWNERSHIP"] != [
            OWNER
        ] or any(
            user != OWNER
            and (
                user in ("PUBLIC", "OILGAS_PROD_DEPLOY")
                or priv not in ("SELECT", "READ", "USAGE", "MONITOR", "REFERENCES")
                or grant.lower() != "false"
            )
            for user, priv, grant in acl[fqn]
        ):
            raise PermissionError("owner or writer drift " + name)
        # Broker read rights exist only during activation. Their entire effective
        # set is verified independently by custody, outside the immutable ACL.
        for grantee, privilege, _ in acl[fqn]:
            if grantee not in {OWNER, VALIDATOR, CONSUMER} or (
                grantee == CONSUMER
                and (privilege, TYPES[kind], name) not in broker_grants
            ):
                raise PermissionError("unapproved release reader")
        acl[fqn] = [row for row in acl[fqn] if row[0] != CONSUMER]
        if fqn == sealed:
            continue
        if kind == "STAGE":
            ddl[fqn] = digest(originals)
            continue
        object_type = "SEMANTIC VIEW" if kind == "SEMANTIC_VIEW" else kind
        (body,) = run.sql(
            "select get_ddl(%s,%s,true)", params=(object_type, name)
        ).fetchone()
        queries[fqn] = run.cur.sfqid
        _check_ddl(fqn, kind, body, root, compiled, semantic)
        ddl[fqn] = digest(body)
        if kind == "TABLE":
            identity = table_identity(run, fqn)
            tables[fqn] = identity["identity"]
            queries["table/" + fqn] = identity["query"]
        elif kind == "CORTEX_AGENT":
            short = fqn.split(".")[-1]
            rows = run.rows("show versions in agent " + fqn)
            (default,) = [
                row for row in rows if str(row["is_default"]).lower() == "true"
            ]
            expected = deployment["pins"][short]
            spec = yaml.safe_load(default["agent_spec"])
            if (
                default["name"] != expected
                or digest(spec) != deployment["versions"][short]["spec"]
            ):
                raise ValueError("agent version drift")
            queries["version/" + fqn] = run.cur.sfqid
            pins[short] = dict(
                default=default["name"],
                version=expected,
                spec=graph["definitions"][fqn],
            )
            models[short] = spec["models"]["orchestration"]
            for s in spec["skills"]:
                scopes.setdefault(s["name"], []).append(short)
    if not all(queries.values()) or len(queries) != len(set(queries.values())):
        raise ValueError("incomplete readback query IDs")
    inventory = dict(
        review_expires=graph["review_expires"],
        stage=dict(
            name=sealed,
            source=digest(manifest["inputs"]),
            rendered=digest(manifest["rendered"]),
        ),
        grants=digest(acl),
        ddl=ddl,
        model=models,
        documents=sorted(digest(r) for r in docs),
        bindings=digest(review["ontology"]),
        policies=dict(
            bronze=bronze,
            review=graph["review_digest"],
            capabilities=graph["capability_digest"],
            retrieval=graph["definitions"]["retrieval-policy"],
            curated=tables,
        ),
    )
    result = dict(
        inventory,
        graph=digest(graph),
        build=graph["build"],
        versions=pins,
        definitions=graph["definitions"],
        dependencies=graph["dependencies"],
        inventory=graph["inventory"],
        skill_scopes=scopes,
        queries=queries,
    )
    return result, graph, t, docs


def baseline(run, directory, dbt_path, hold):
    result, _, _, _ = _inspect(run, directory, dbt_path, hold, OWNER)
    return dict(
        result, versions={k: v["version"] for k, v in result["versions"].items()}
    )


def observe(run, directory, dbt_path, local, expected, hold):
    """Require real service probes and independent fact-grain agreement, not row counts."""
    from ops.augmented import search
    from ops.verified_examples import execute

    result, graph, t, docs = _inspect(
        run, directory, dbt_path, hold, "OILGAS_VALIDATOR"
    )
    if result["graph"] != expected["graph"] or set(result["queries"].values()) & set(
        expected["queries"].values()
    ):
        raise ValueError("owner comparison missing or replayed")
    hold.check()
    result["examples"] = execute(run, t, local)
    if not all(r["agrees"] and r["query"] for r in result["examples"].values()):
        raise ValueError("semantic disagreement")
    result["search"] = {}
    members = {r["doc"]: r for r in docs}
    services = run.rows("show cortex search services in schema " + t.ai)
    for scope, (service, _, attrs) in read("search/service_registry.yaml").items():
        hold.check()
        (state,) = [r for r in services if r["name"] == service]
        if (
            state["serving_state"] != "ACTIVE"
            or state["indexing_state"] == "FAILED"
            or state["warehouse"] != "OILGAS_PROD_INDEX_WH"
            or set(c.strip() for c in state["attribute_columns"].split(","))
            != set(attrs)
            or int(state["source_data_num_rows"]) < 1
        ):
            raise ValueError("search state or policy")
        proofs = {}
        for row in docs:
            if row["scope"] == scope:
                hold.check()
                answer = search(
                    run,
                    t,
                    scope.upper(),
                    row["title"] or "report",
                    {"DOC_ID": row["doc"]},
                    members,
                )
                proofs[digest(row)] = answer["query"]
        if not proofs or not all(proofs.values()):
            raise ValueError("unproven search service")
        result["search"][t.ai + "." + service] = dict(
            corpus=graph["corpus"],
            ready=True,
            query_id=next(iter(proofs.values())),
            probes=proofs,
            embedding=state["embedding_model"],
            indexing=state["indexing_state"],
        )
    validate_observed(graph, result, expected)
    return result


@contextmanager
def reader_session(actor, op, manifest, attempt):
    from ops.allowance import lease
    from ops.session import Run, sf

    role = {
        "owner": OWNER,
        "validator": "OILGAS_VALIDATOR",
        "dev_author": "OILGAS_DEV_AUTHOR",
        "dev_validator": "OILGAS_DEV_VALIDATOR",
        "dev_ci": "OILGAS_DEV_CI",
    }[actor]
    env = "DEV" if actor.startswith("dev_") else "PROD"
    if manifest.get("environment", env) != env:
        raise PermissionError("reader environment")
    connection = os.environ["OILGAS_" + actor.upper() + "_CONNECTION"]
    if not re.fullmatch("[a-zA-Z0-9_-]+", connection):
        raise PermissionError("reader identity")
    with (
        lease(
            op,
            "candidate" if actor == "dev_ci" else "validation",
            binding=manifest["commit"],
            attempt=attempt,
        ) as hold,
        sf.connect(
            connection_name=connection,
            role=role,
            warehouse=f"OILGAS_{env}_QUERY_WH",
            login_timeout=20,
            network_timeout=60,
            client_session_keep_alive=False,
            enable_server_session_keep_alive_auto_detection=False,
            session_parameters=dict(
                QUERY_TAG=op,
                STATEMENT_TIMEOUT_IN_SECONDS=90,
                STATEMENT_QUEUED_TIMEOUT_IN_SECONDS=10,
            ),
        ) as con,
    ):
        run = Run(con)
        run.role = role
        run.deadline = hold.deadline
        run.sql("use secondary roles none")
        loc, org, account, actual, user = run.sql(
            "select current_account(), current_organization_name(), current_account_name(),current_role(),current_user()"
        ).fetchone()
        if loc != os.environ["OILGAS_LOCATOR"] or os.environ[
            "SNOWFLAKE_ACCOUNT"
        ].upper() not in {loc, org + "-" + account}:
            raise PermissionError("validator account mismatch")
        if (
            not user
            or actual != role
            or (actor == "validator") != (user == "OILGAS_VALIDATOR_SVC")
            or actor in {"dev_validator", "dev_ci"}
            and user != role + "_SVC"
        ):
            raise PermissionError("misbound authority")
        run.user = user
        yield run, hold


def capture(args, manifest):
    import duckdb

    owner = args.capture == "owner"
    if args.output.exists() or args.output.is_symlink():
        raise PermissionError("unused private receipt path required")
    op = "readback-" + manifest["release"] + "-" + args.capture
    with reader_session(args.capture, op, manifest, args.attempt) as (run, hold):
        if owner:
            result = baseline(run, args.directory, args.dbt, hold)
        else:
            with duckdb.connect(str(args.local), read_only=True) as local:
                result = observe(
                    run, args.directory, args.dbt, local, _json(args.expected), hold
                )
    with args.output.open("xb") as out:
        out.write(canonical(result))
    print(json.dumps(dict(mode=args.capture, receipt=digest(result))))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("dbt", type=Path)
    p.add_argument("--observed", type=Path)
    p.add_argument("--expected", type=Path)
    p.add_argument("--capture", choices=["owner", "validator"])
    p.add_argument("--local", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--attempt", default=1, type=int)
    args = p.parse_args()
    if args.capture:
        if (
            args.observed
            or not args.output
            or bool(args.local) != (args.capture == "validator")
            or bool(args.expected) != (args.capture == "validator")
        ):
            p.error("capture needs --output and validator needs --expected and --local")
        m, _, _ = verify(args.directory, args.dbt)
        return capture(args, m)
    if args.output or args.local:
        p.error("reader inputs require --capture")
    if bool(args.observed) != bool(args.expected):
        p.error("supply both independent readbacks")
    m, graph, delivery = verify(args.directory, args.dbt)
    checks = None
    if args.observed:
        checks = digest(
            validate_observed(graph, _json(args.observed), _json(args.expected))
        )
    print(
        json.dumps(
            dict(
                manifest=digest(m),
                graph=digest(graph),
                deployment=digest(delivery),
                compared=checks,
                mode="offline",
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
