"""Idempotent custody handoff for isolated replacement builds. No eligibility writes."""

import re
from collections import Counter

from ai.knowledge.succession import REPLACEMENTS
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
    if graph["environment"] != "PROD" or rid not in REPLACEMENTS:
        raise PermissionError("candidate only")
    pattern = rf"OILGAS_(?:GOLD|SILVER)_PROD\.[A-Z0-9_]+_{rid}\.[A-Z0-9_]+"
    expected = {n for n in graph["order"] if re.fullmatch(pattern, n)}
    schemas = {n.rsplit(".", 1)[0] for n in expected}
    if len(schemas) != 10 or len(expected) != 95 or len(graph["agents"]) != 7:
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
    if current.keys() != expected or Counter(k for k, n in current.values()) != Counter(
        TABLE=36,
        VIEW=22,
        SEMANTIC_VIEW=18,
        CORTEX_AGENT=7,
        CORTEX_SEARCH_SERVICE=3,
        PROCEDURE=6,
        FUNCTION=2,
        STAGE=1,
    ):
        raise ValueError("missing dependency or unexpected kind")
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


def transfer(admin, graph, deployment, journal):
    if (
        admin.role != "ACCOUNTADMIN"
        or deployment["closure"] != digest(graph)
        or set(deployment["pins"]) != set(graph["agents"])
        or len(deployment["documents"]) != 7
        or len(deployment["examples"]) != 23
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
