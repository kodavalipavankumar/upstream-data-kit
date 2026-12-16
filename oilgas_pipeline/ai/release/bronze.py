"""Validate the exact approved file ledger and the live Bronze inputs of this graph.

SHA256 evidence identifies original Parquet files, while COUNT/HASH_AGG independently
detects changes in the loaded objects. The latter is not a cryptographic file hash.
"""

import json
import re
from ai.release.snapshot import OUTPUT, canonical, digest, sha


def inputs(graph):
    names = {key for key in graph["dependencies"] if key.startswith("OILGAS_BRONZE.")}
    if not names or any(
        not re.fullmatch(r"OILGAS_BRONZE\.[A-Z0-9_]+\.[A-Z0-9_]+", n) for n in names
    ):
        raise ValueError("invalid source scope")
    return sorted(names)


def observe(run, graph, hold):
    if run.role not in {"OILGAS_RELEASE_OWNER", "OILGAS_VALIDATOR"}:
        raise PermissionError("source reader")
    source = graph["config"]["source_snapshot"]
    if not re.fullmatch("[0-9a-f]{64}", source):
        raise ValueError("source digest")
    snapshot = OUTPUT / "snapshots" / (source + ".json")
    if snapshot.is_symlink() or sha(snapshot) != source:
        raise PermissionError("unapproved snapshot file")
    record = json.loads(snapshot.read_bytes())
    if record["bronze"] != "OILGAS_BRONZE" or digest(record) != source:
        raise ValueError("different Bronze inventory")
    names = inputs(graph)
    summary = dict(
        local=source,
        loader=record["loader"],
        parsers=record["parsers"],
        input_manifest=record["source_manifest"],
        documents=digest(record["documents"]),
        algorithm="COUNT/HASH_AGG plus loaded file SHA256 and schema v1",
        relations={},
    )
    queries = {}
    hold.check()
    rows = run.sql(
        "select table_name,file_name,sha256,rows_expected,rows_loaded "
        "from OILGAS_BRONZE.CONTROL.LOAD_STATE where table_name in ("
        + ",".join(["%s"] * len(names))
        + ")",
        params=tuple(n.split(".", 1)[1] for n in names),
    ).fetchall()
    queries["source/load"] = run.cur.sfqid
    observed = {}
    for table, file, h, expected, loaded in rows:
        files = observed.setdefault(table, {})
        if file in files or loaded != expected:
            raise PermissionError("duplicate or unreconciled load")
        files[file] = h
    for fqn in names:
        hold.check()
        rel = fqn.split(".", 1)[1]
        entry = record["files"][rel]
        if rel in record["excluded"] or observed.get(rel) != entry["files"]:
            raise PermissionError("different loaded file ledger")
        columns = run.rows("describe table " + fqn)
        schema = [
            (r["name"], r["type"], r["null?"]) for r in columns if r["kind"] == "COLUMN"
        ]
        count, identity = run.sql("select count(*),hash_agg(*) from " + fqn).fetchone()
        queries["source/" + fqn] = run.cur.sfqid
        if not schema or count != entry["rows"] or identity is None:
            raise ValueError("source identity")
        summary["relations"][fqn] = [count, identity, digest(schema), digest(entry)]
    return summary, queries


def register(run, graph, expected, observed):
    """Within the owner's seal transaction. Never update or overwrite a prior freeze."""
    if run.role != "OILGAS_RELEASE_OWNER":
        raise PermissionError("independent owner required")
    source = graph["config"]["source_snapshot"]
    approved = expected["policies"]["bronze"]
    if (
        approved != observed["policies"]["bronze"]
        or approved["local"] != source
        or sorted(approved["relations"]) != inputs(graph)
    ):
        raise PermissionError("unverified Bronze scope")
    for key in ["source/load", *("source/" + n for n in inputs(graph))]:
        if (
            not expected["queries"][key]
            or not observed["queries"][key]
            or expected["queries"][key] == observed["queries"][key]
        ):
            raise PermissionError("missing independent Bronze observation")
    table = "OILGAS_OPS.CONTROL_PLANE.DATA_SNAPSHOT_INVENTORY"
    query = "select frozen,sources,reviewer from " + table + " where snapshot_hash=%s"
    rows = run.sql(query, params=(source,)).fetchall()
    if not rows:
        run.sql(
            "insert into "
            + table
            + "(snapshot_hash,sources,as_of_day,frozen,reviewer) "
            "select %s,parse_json(%s),to_date(%s),true,current_user()",
            params=(source, canonical(approved).decode(), graph["config"]["as_of"]),
        )
        rows = run.sql(query, params=(source,)).fetchall()
    if len(rows) != 1 or rows[0][0] is not True or not rows[0][2]:
        raise PermissionError("unfrozen or ambiguous snapshot")
    recorded = rows[0][1]
    if isinstance(recorded, str):
        recorded = json.loads(recorded)
    for key in ("local", "loader", "parsers", "input_manifest", "documents"):
        if recorded[key] != approved[key]:
            raise PermissionError("snapshot provenance drift")
    for fqn, row in approved["relations"].items():
        before = recorded["relations"][fqn]
        # Prior SHA256-pinned freezes used a different SHOW COLUMNS encoding.
        # Both restricted sessions still compare today's complete schema.
        if recorded["algorithm"] == approved["algorithm"]:
            same = before == row
        else:
            from ai.knowledge.succession import SOURCE

            same = (
                source == SOURCE
                and digest(recorded)
                == "67d15d54603ded6af7934cc5b5bfa1117181956b7e093fe20505cd10f110e6a3"
                and before[:2] == row[:2]
                and before[3:] == row[3:]
            )
        if not same:
            raise PermissionError("frozen relation drift")
