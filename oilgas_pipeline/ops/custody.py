"""Idempotent custody handoff. Plans can replay history but transfers require a fresh build."""

import re
import argparse
from pathlib import Path
import json
from collections import Counter

from ai.knowledge.succession import REPLACEMENTS
from ai.knowledge.authorization import future
from ai.ci.semantic import Target
from ai.release.snapshot import digest

BUILDER = "OILGAS_PROD_DEPLOY"
OWNER = "OILGAS_RELEASE_OWNER"
TYPES = {
    "TABLE": "TABLE",
    "VIEW": "VIEW",
    "SEMANTIC_VIEW": "SEMANTIC VIEW",
    "CORTEX_AGENT": "AGENT",
    "CORTEX_SEARCH_SERVICE": "CORTEX SEARCH SERVICE",
    "PROCEDURE": "PROCEDURE",
    "FUNCTION": "FUNCTION",
    "STAGE": "STAGE",
}
SIGNATURE = r"(?:\((?:FLOAT|VARCHAR)(?:, (?:FLOAT|VARCHAR))*\))?"


def handoff(graph, builder, owner):
    """Plan only the exact objects in the rebuilt graph. Restart from observed grants."""
    rid = graph["release"]
    if graph["environment"] != "PROD":
        raise PermissionError("candidate only")
    historical = rid in REPLACEMENTS
    if not historical:
        future(Target("PROD", rid))
    pattern = rf"OILGAS_(?:GOLD|SILVER)_PROD\.[A-Z0-9_]+_{rid}\.[A-Z0-9_]+"
    expected = {n for n in graph["order"] if re.fullmatch(pattern, n)}
    schemas = {n.rsplit(".", 1)[0] for n in expected}
    if historical:
        if len(schemas) != 10 or len(expected) != 95 or len(graph["agents"]) != 7:
            raise ValueError("incomplete historical inventory")
    elif (
        not expected
        or expected != graph["inventory"].keys()
        or not graph["build"]
        or not graph["commit"]
        or not graph["review_digest"]
        or graph["config"]["review_digest"] != graph["review_digest"]
        or graph["order"] != order_for(graph)
    ):
        raise ValueError("incomplete physical inventory")

    def scope(rows):
        return {
            (x["granted_on"], x["name"], x["privilege"])
            for x in rows
            if re.search(rid + r"(?:$|\.)", x["name"])
            and x["name"].startswith(("OILGAS_GOLD_PROD.", "OILGAS_SILVER_PROD."))
        }

    before = scope(builder)
    secured = scope(owner)
    if not historical:
        # A separate release-bound connector is read back by ai.mcp.native.
        companion = f"OILGAS_GOLD_PROD.EXTERNAL_{rid}"
        secured = {
            g
            for g in secured
            if g[1]
            not in {
                companion,
                *(
                    companion + "." + k
                    for k in ("TRAINING_MCP", "EXTERNAL_TRAINING_AGENT", "SPEC")
                ),
            }
        }
    stage = f"OILGAS_GOLD_PROD.OPS.SEALED_{rid}"
    work = f"OILGAS_GOLD_PROD.OPS.WORK_{rid}"
    if ("STAGE", stage, "OWNERSHIP") not in secured or before & secured & {
        (k, n, p) for k, n, p in before if p == "OWNERSHIP"
    }:
        raise PermissionError("stage or ownership drift")
    current = {}
    for k, n, p in before | secured:
        if p != "OWNERSHIP" or n == stage:
            continue
        fqn = n.split("(")[0]
        if k not in TYPES or not re.fullmatch(pattern + SIGNATURE, n) or fqn in current:
            raise ValueError("unexpected object")
        current[fqn] = (k, n)
    if (
        current.keys() != expected
        or historical
        and Counter(k for k, n in current.values())
        != Counter(
            TABLE=36,
            VIEW=22,
            SEMANTIC_VIEW=18,
            CORTEX_AGENT=7,
            CORTEX_SEARCH_SERVICE=3,
            PROCEDURE=6,
            FUNCTION=2,
            STAGE=1,
        )
    ):
        raise ValueError("missing dependency or unexpected kind")
    if not historical and {k: v[0] for k, v in current.items()} != graph["inventory"]:
        raise ValueError("deployed object type drift")
    changes = [
        f"GRANT USAGE ON SCHEMA {s} TO ROLE {OWNER}"
        for s in sorted(schemas)
        if ("SCHEMA", s, "USAGE") not in secured
    ]
    for fqn in graph["order"]:
        if fqn in current:
            k, n = current[fqn]
            if (k, n, "OWNERSHIP") in before:
                changes.append(
                    f"GRANT OWNERSHIP ON {TYPES[k]} {n} TO ROLE {OWNER} COPY CURRENT GRANTS"
                )
    for k, n, p in sorted(
        before, key=lambda row: (row[2] == "USAGE", row[2] == "READ", row)
    ):
        if p == "OWNERSHIP":
            continue
        if not (
            (
                k == "SCHEMA"
                and n in schemas
                and (
                    p == "USAGE" or p in {"CREATE " + value for value in TYPES.values()}
                )
            )
            or (
                k == "STAGE"
                and (n == work and p in ("READ", "WRITE") or n == stage and p == "READ")
            )
        ):
            raise PermissionError("unexpected builder grant")
        changes.append(f"REVOKE {p} ON {k} {n} FROM ROLE {BUILDER}")
    return changes


def order_for(graph):
    from ai.release.closure import order

    return order(graph["dependencies"])


def transfer(admin, graph, deployment, journal, *, directory, dbt_path):
    from ai.release.verify import verify

    _, checked_graph, receipt = verify(directory, dbt_path)
    if (
        admin.role != "ACCOUNTADMIN"
        or graph != checked_graph
        or deployment != receipt
        or deployment["closure"] != digest(graph)
        or set(deployment["pins"]) != set(graph["agents"])
    ):
        raise PermissionError("unverified delivery")

    def inspect():
        (svc,) = admin.rows("show users like 'OILGAS_PROD_DEPLOY_SVC'")
        if str(svc["disabled"]).lower() != "true" or svc["default_role"] != BUILDER:
            raise PermissionError("builder active")
        return handoff(
            graph,
            admin.rows("show grants to role " + BUILDER),
            admin.rows("show grants to role " + OWNER),
        )

    for statement in inspect():
        admin.sql(statement)
        journal(statement, admin.cur.sfqid)
    if inspect():
        raise RuntimeError("custody incomplete")
    return admin.cur.sfqid


VALIDATOR = "OILGAS_VALIDATOR"
CONSUMER = "OILGAS_PROD_CONSUMER"
DOCS = "OILGAS_DOCS_ONLY"
STRUCTURED = "OILGAS_STRUCTURED_ONLY"
READERS = {VALIDATOR, CONSUMER, DOCS, STRUCTURED}


def permissions(graph, role):
    """Exact release grants. The two negative-test roles never inherit an agent or skill."""
    from ai.release.verify import _name
    from ai.ci.render import read

    t = Target(graph["environment"], graph["release"])
    future(t)
    if t.env != "PROD" or role not in READERS or not graph["build"]:
        raise PermissionError("reader scope")
    full = role in {CONSUMER, VALIDATOR}
    schema = t.schema("KNOWLEDGE")
    membership = schema + ".APPROVED_DOCUMENT_REVISIONS"
    inventory = graph["inventory"]
    if inventory.get(membership) != "VIEW":
        raise ValueError("live release membership view required")
    objects = set()
    grants = {
        ("USAGE", "DATABASE", t.db),
        ("USAGE", "WAREHOUSE", "OILGAS_PROD_QUERY_WH"),
    }
    if role != STRUCTURED:
        # A single stage contains all scope originals. Only the full-service
        # identities receive READ. DOCS_ONLY exercises isolated retrieval.
        objects.add(membership)
        for service, table, _ in read("search/service_registry.yaml").values():
            objects.update((t.ai + "." + service, schema + "." + table))
    if full:
        objects.update(
            n
            for n, k in inventory.items()
            if k in {"CORTEX_AGENT", "FUNCTION", "PROCEDURE", "STAGE"}
        )
        grants.update(
            {
                ("READ", "STAGE", f"{t.db}.OPS.SEALED_{t.release}"),
                ("USAGE", "SCHEMA", t.db + ".OPS"),
            }
        )
    if role != DOCS:
        objects.add(schema + ".GLOSSARY")
        objects.update(n for n, k in inventory.items() if k == "SEMANTIC_VIEW")
        for name in list(objects):
            objects.update(
                d
                for d in graph["dependencies"][name]
                if d.startswith(t.schema("MART") + ".")
            )
    if role == VALIDATOR:
        # The validator additionally fingerprints tables and reads back DDL.
        grants.add(("USAGE", "DATABASE", "OILGAS_SILVER_PROD"))
        objects.update(inventory)
    for fqn in objects:
        kind = inventory[fqn]
        name = _name(fqn, kind)
        grants.add(("USAGE", "SCHEMA", fqn.rsplit(".", 1)[0]))
        priv = (
            "READ"
            if kind == "STAGE"
            else ("SELECT" if kind in {"TABLE", "VIEW", "SEMANTIC_VIEW"} else "USAGE")
        )
        grants.add((priv, TYPES[kind], name))
        if kind == "CORTEX_AGENT":
            grants.add(("MONITOR", "AGENT", name))
        if kind == "SEMANTIC_VIEW" and role == VALIDATOR:
            grants.add(("REFERENCES", "SEMANTIC VIEW", name))
    return grants


def _held(admin, role):
    return {
        (
            r["privilege"],
            TYPES.get(r["granted_on"], r["granted_on"].replace("_", " ")),
            r["name"],
        )
        for r in admin.rows("show grants to role " + role + " include hierarchy")
    }


def _audit(admin, graph, roles):
    """Run from the managed grant authority. Never infer absence from restricted SHOW results."""
    if admin.role != "ACCOUNTADMIN" or not roles or not set(roles) <= READERS:
        raise PermissionError("managed grant authority")
    from ops.preflight import role_audit

    role_audit(admin)
    rid = graph["release"]
    if handoff(
        graph,
        admin.rows("show grants to role " + BUILDER),
        admin.rows("show grants to role " + OWNER),
    ):
        raise PermissionError("incomplete owner transfer")
    schemas = {n.rsplit(".", 1)[0] for n in graph["inventory"]}
    schemas.add("OILGAS_GOLD_PROD.OPS")
    for kind, names in (
        ("database", ["OILGAS_GOLD_PROD", "OILGAS_SILVER_PROD"]),
        ("schema", sorted(schemas)),
    ):
        for name in names:
            if admin.rows("show future grants in " + kind + " " + name):
                raise PermissionError("mutable future grants")
    missing = {}
    for role in sorted(READERS | {BUILDER, "PUBLIC"}):
        allowed = permissions(graph, role) if role in READERS else set()
        held = _held(admin, role)
        if role in {VALIDATOR, CONSUMER}:
            from ai.mcp.native import grants as external

            external_allowed = external(Target("PROD", rid), role)
        else:
            external_allowed = set()
        for grant in held:
            if (
                re.search("_" + rid + r"(?:$|[.])", grant[2])
                and grant not in allowed
                and grant not in external_allowed
            ):
                raise PermissionError("unexpected or inherited release access")
            if (
                role in READERS
                and role != VALIDATOR
                and grant[2].startswith(
                    ("OILGAS_BRONZE.", "OILGAS_GOLD_PROD.KNOWLEDGE.")
                )
            ):
                raise PermissionError("unscoped source access")
        if role in roles:
            missing[role] = allowed - held
    return missing


def authorize(admin, graph, roles, journal, *, directory, dbt_path, check=False):
    from ai.release.verify import verify

    _, rebuilt, _ = verify(directory, dbt_path)
    if rebuilt != graph:
        raise PermissionError("untrusted grants")
    missing = _audit(admin, graph, roles)
    if not check and CONSUMER in roles:
        from ai.control_plane.evidence import PLANE
        from ops.protected import inventory

        pending = admin.sql(
            "select digest from "
            + PLANE
            + "ACTIVE_RELEASE where environment='PROD' and release_id=%s and pending_op is not null",
            params=(graph["release"],),
        ).fetchall()
        if len(pending) != 1 or inventory(pending[0][0])[0]["graph"] != graph:
            raise PermissionError("broker requires pending sealed cutover")
    if not check:
        for role, grants in missing.items():
            for sql in statements(grants, role):
                admin.sql(sql)
                journal(sql, admin.cur.sfqid)
        missing = _audit(admin, graph, roles)
    if any(missing.values()):
        raise PermissionError("incomplete release privileges")
    return digest({role: sorted(permissions(graph, role)) for role in sorted(roles)})


def statements(grants, role):
    if role not in READERS:
        raise PermissionError("unknown reader")
    for priv, kind, name in sorted(
        grants, key=lambda x: (x[1] != "DATABASE", x[1] != "SCHEMA", x)
    ):
        yield f"GRANT {priv} ON {kind} {name} TO ROLE {role}"


def surplus(rows, keep):
    """Only direct grants in the managed release namespace, never object deletion."""
    wanted = set()
    allowed = set(TYPES.values()) | {"SCHEMA", "EXTERNAL MCP SERVER", "INTEGRATION"}
    for row in rows:
        name = row["name"]
        if not name or not re.match(
            "OILGAS_(?:(?:GOLD|SILVER)_PROD[.]|TRAINING_PROD_)", name
        ):
            continue
        match = re.fullmatch(
            r"(?:OILGAS_(?:GOLD|SILVER)_PROD\.(?:[A-Z0-9_]+_|OPS\.SEALED_)|OILGAS_TRAINING_PROD_)(R\d{4,10})(?:\.[A-Z0-9_]+"
            + SIGNATURE
            + r")?",
            name,
        )
        kind = TYPES.get(row["granted_on"], row["granted_on"].replace("_", " "))
        if not match:
            if re.search(r"_R\d+", name):
                raise PermissionError("unexpected release name")
            continue
        if match[1] == keep:
            continue
        if (
            kind not in allowed
            or row["privilege"] not in {"MONITOR", "USAGE", "READ", "SELECT"}
            or row["grantee_name"] != CONSUMER
            or str(row["grant_option"]).lower() != "false"
        ):
            raise PermissionError("unsafe release grant")
        wanted.add((row["privilege"], kind, name))
    return sorted(wanted, key=lambda g: (g[1] == "SCHEMA", g))


def reconcile(admin, graph, journal):
    if admin.role != "ACCOUNTADMIN":
        raise PermissionError("managed grant authority")
    from ai.control_plane.evidence import PLANE
    from ops.protected import inventory

    def pinned():
        rows = admin.sql(
            "select a.release_id,a.digest from "
            + PLANE
            + "ACTIVE_RELEASE a join "
            + PLANE
            + "ELIGIBLE_RELEASE e on e.release_id=a.release_id and e.digest=a.digest "
            "where a.environment='PROD' and a.pending_op is null and a.verify_op is null"
        ).fetchall()
        if len(rows) != 1 or rows[0][0] != graph["release"]:
            raise PermissionError("unstable route")
        return rows[0][1]

    seal = pinned()
    if inventory(seal)[0]["graph"] != graph:
        raise PermissionError("unrelated inventory")

    def remaining():
        return surplus(admin.rows("show grants to role " + CONSUMER), graph["release"])

    revoked = []
    for priv, kind, name in remaining():
        if pinned() != seal:
            raise PermissionError("route changed while removing superseded access")
        sql = f"REVOKE {priv} ON {kind} {name} FROM ROLE {CONSUMER}"
        admin.sql(sql)
        journal(sql, admin.cur.sfqid)
        revoked.append(admin.cur.sfqid)
    if (
        remaining()
        or pinned() != seal
        or any(_audit(admin, graph, {CONSUMER}).values())
    ):
        raise PermissionError("broker entitlement drift")
    return digest([seal, revoked])


def withdraw(admin, graph, journal):
    """Idempotently remove a revoked candidate's dynamic rights. Never drop its objects."""
    from ai.control_plane.evidence import PLANE
    from ai.mcp.native import grants

    if admin.role != "ACCOUNTADMIN":
        raise PermissionError("managed grant authority")
    rid = graph["release"]
    future(Target("PROD", rid))
    authorized = permissions(graph, CONSUMER) | grants(Target("PROD", rid), CONSUMER)

    def ensure_revoked():
        rows = admin.sql(
            "select distinct m.digest from "
            + PLANE
            + "SEALED_RELEASE_MANIFEST m join "
            + PLANE
            + "CURRENT_REVOCATIONS r on r.object_hash=m.digest where m.release_id=%s and "
            "m.definition:graph::varchar=%s and r.effective_at<=current_timestamp() "
            "and not exists(select 1 from "
            + PLANE
            + "ELIGIBLE_RELEASE e where e.release_id=m.release_id)",
            params=(rid, digest(graph)),
        ).fetchall()
        if len(rows) != 1 or not re.fullmatch(r"[a-f0-9]{64}", rows[0][0]):
            raise PermissionError("no revoked graph")
        return rows[0][0]

    def remaining():
        rows = admin.rows("show grants to role " + CONSUMER)
        found = surplus(
            [r for r in rows if re.search("_" + rid + r"(?:[.]|$)", r["name"] or "")],
            None,
        )
        if set(found) - authorized:
            raise PermissionError("unexpected access")
        return found

    seal = ensure_revoked()
    ids = []
    for priv, kind, name in remaining():
        if ensure_revoked() != seal:
            raise PermissionError("revocation changed")
        sql = f"REVOKE {priv} ON {kind} {name} FROM ROLE {CONSUMER}"
        admin.sql(sql)
        journal(sql, admin.cur.sfqid)
        ids.append(admin.cur.sfqid)
    if (
        remaining()
        or ensure_revoked() != seal
        or any(
            re.search("_" + rid + r"(?:[.]|$)", g[2]) for g in _held(admin, CONSUMER)
        )
    ):
        raise PermissionError("revocation incomplete")
    return digest([seal, ids])


def main():
    from ai.release.verify import verify
    from ops.session import session, OUT
    from ops.allowance import lease

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("dbt", type=Path)
    p.add_argument(
        "action",
        choices=["plan", "transfer", "authorize", "check", "reconcile", "withdraw"],
    )
    p.add_argument("--role", action="append", choices=sorted(READERS))
    p.add_argument("--attempt", type=int, default=1)
    p.add_argument("--restored", action="store_true")
    args = p.parse_args()
    roles = set(args.role or [VALIDATOR])
    manifest, graph, delivery = verify(args.directory, args.dbt)
    rid = graph["release"]
    if args.action == "plan":
        for role in sorted(roles):
            for statement in statements(permissions(graph, role), role):
                print(statement + ";")
        return
    operation = f"custody-{rid}-{args.action}"
    with (
        lease(
            operation, "validation", binding=manifest["commit"], attempt=args.attempt
        ) as hold,
        session(
            restored_snapshot=manifest["source"] if args.restored else None
        ) as admin,
    ):
        admin.deadline = hold.deadline

        def journal(sql, query):
            event = dict(
                operation=operation,
                statement=digest(sql),
                query=query,
                graph=digest(graph),
            )
            with (OUT / (operation + ".jsonl")).open("a", encoding="utf8") as log:
                log.write(json.dumps(event) + "\n")

        paths = dict(directory=args.directory, dbt_path=args.dbt)
        if args.action in {"reconcile", "withdraw"} or (
            args.action == "authorize" and CONSUMER in roles
        ):
            admin.sql("use warehouse OILGAS_PROD_QUERY_WH")
        if args.action == "withdraw":
            proof = withdraw(admin, graph, journal)
        elif args.action == "reconcile":
            proof = reconcile(admin, graph, journal)
        elif args.action == "transfer":
            proof = transfer(admin, graph, delivery, journal, **paths)
        else:
            proof = authorize(
                admin, graph, roles, journal, check=args.action == "check", **paths
            )
        print(json.dumps(dict(operation=operation, proof=proof)))


if __name__ == "__main__":
    main()
