"""Full candidate construction from an isolated namespace and approved originals."""

from pathlib import Path
from time import monotonic, sleep
import json
import re

from ai.ci.render import read
from ai.release.snapshot import digest
from ops.session import records
from ops.augmented import search
from ai.ci.semantic import views


def verified_queries(target):
    """Run every registered example, including additional queries on the same view."""
    result = {}
    for key, view in views(target).items():
        section = view["ddl"].split("AI_VERIFIED_QUERIES (", 1)[1]
        statements = re.findall(r"^\s*SQL '(SELECT [^']+)'\s*$", section, re.M)
        if not statements or len(statements) != len(
            re.findall(r"^\s*QUESTION ", section, re.M)
        ):
            raise ValueError("missing or malformed semantic example " + key)
        for i, sql in enumerate(statements, 1):
            if sql.count("SEMANTIC_VIEW(" + view["name"] + " ") != 1 or ";" in sql:
                raise ValueError("wrong semantic example " + key)
            result[key if i == 1 else f"{key}_{i}"] = sql
    return result


def serving_members(cur, t, checksum, as_of, *, manifest):
    """Read the live release-scoped view without exposing private review records."""
    from datetime import date, datetime, timezone
    from ai.knowledge.authorization import future

    future(t)
    if (
        not manifest
        or manifest["environment"] != t.env
        or manifest["release"] != t.release
        or manifest["config"]["as_of"] != as_of
        or manifest["corpus"] != checksum
        or not manifest["config"]["review_digest"]
        or date.fromisoformat(as_of) > datetime.now(timezone.utc).date()
    ):
        raise PermissionError("missing serving authorization")
    rows = records(
        cur.execute(
            f"""select doc_id as doc, revision_id as revision, content_hash, stage_path as address,
            scope_name as scope, domain, iff(scope_name='knowledge',title,null) as title
            from {t.schema("KNOWLEDGE")}.APPROVED_DOCUMENT_REVISIONS
            order by iff(scope_name='knowledge',1,0), doc_id"""
        )
    )
    if not rows or digest(rows) != checksum:
        raise PermissionError("review changed or revoked")
    return rows


def reviewed(cur, t, checksum, as_of, *, manifest=None):
    # Reconstruct the registered corpus in the original deterministic file order.
    rows = records(
        cur.execute(
            f"""select doc_id as doc,revision_id as revision,content_hash,stage_path as address,
        scope_name as scope,domain,iff(scope_name='knowledge',title,null) as title
        from {t.db}.KNOWLEDGE.APPROVED_REVISIONS where release_id=%s and status='APPROVED'
        and effective_date<=to_date(%s) and nullif(trim(reviewer),'') is not null
        order by iff(scope_name='knowledge',1,0), doc_id""",
            (t.release, as_of),
        )
    )
    if (
        not rows
        or digest(rows) != checksum
        or len({r["doc"] for r in rows}) != len(rows)
    ):
        raise PermissionError("corpus review or effective date mismatch")
    if int(t.release[1:]) > 8:
        from ai.knowledge.authorization import for_manifest

        if not manifest or (manifest["environment"], manifest["release"]) != (
            t.env,
            t.release,
        ):
            raise PermissionError("missing release review")
        review = for_manifest(manifest)
        decisions = records(
            cur.execute(
                f"""select doc_id, reviewer, title, publisher, license_note, status, effective_date
                from {t.db}.KNOWLEDGE.APPROVED_REVISIONS where release_id=%s""",
                (t.release,),
            )
        )
        expected = review["decisions"]
        if (
            rows != review["documents"]
            or len(decisions) != len(expected)
            or {row["doc_id"] for row in decisions} != expected.keys()
        ):
            raise PermissionError("revision membership drift")
        for row in decisions:
            decision = expected[row["doc_id"]]
            if (
                str(row["effective_date"]) != decision["effective"]
                or row["license_note"] != decision["license"]
                or any(
                    row[k] != decision[k]
                    for k in ("reviewer", "title", "publisher", "status")
                )
            ):
                raise PermissionError("revision decision drift")
    return rows


def deploy(candidate, artifacts, folder, corpus, *, wait_seconds=300):
    """No release gate authority. Fail on partial delivery, and suspend every service created here."""
    t = candidate.t
    if t.release == "R0001" or not 1 <= wait_seconds <= 600:
        raise PermissionError("candidate scope")
    end = monotonic() + wait_seconds
    cur = candidate.cur
    docs = {r["doc"]: r for r in corpus}
    scopes = {
        t.ai + "." + v[0]: k for k, v in read("search/service_registry.yaml").items()
    }
    health = {}

    class Run:
        def sql(self, sql, params=None):
            if getattr(candidate, "hold", None) is not None:
                candidate.hold.check()
            return cur.execute(sql, params)

    runner = Run()
    runner.cur = cur

    def ready(fqn, review):
        scope = scopes[fqn]
        members = [d for d in docs if docs[d]["scope"] == scope]
        if not members or digest(review) != candidate.manifest["corpus"]:
            raise ValueError("empty or changed service")
        while monotonic() < end:
            rows = records(
                candidate.run(
                    "search_state", "show cortex search services in schema " + t.ai
                )
            )
            (s,) = [s for s in rows if s["name"] == fqn.split(".")[-1]]
            if "FAILED" in (s["indexing_state"], s["serving_state"]):
                raise RuntimeError("indexing failed")
            if (
                s["serving_state"] == "ACTIVE"
                and int(s.get("source_data_num_rows") or 0) > 0
            ):
                break
            sleep(2)
        else:
            raise TimeoutError("search unavailable")
        for doc in members:
            receipt = search(
                runner,
                t,
                scope.upper(),
                docs[doc]["title"] or "report",
                {"DOC_ID": doc},
                docs,
            )
            health[doc] = dict(
                query=receipt["query"], result=digest(receipt["results"])
            )
        return True

    if records(
        candidate.run("check_empty", "show cortex search services in schema " + t.ai)
    ):
        raise PermissionError("reconcile existing Search services")
    try:
        # Run the data checks while the dbt query window is still active.
        # Version commits can outlast the X-Small warehouse idle period.
        examples = {}
        for key, sql in verified_queries(t).items():
            (n,) = candidate.run(key, "select count(*) from (" + sql + ")").fetchone()
            if n <= 0:
                raise ValueError("empty semantic view " + key)
            examples[key] = dict(rows=n, query=cur.sfqid)
        graph, pins = candidate.deploy_full(artifacts, corpus, ready)
        if set(health) != set(docs) or set(pins) != set(graph["agents"]):
            raise ValueError("deployment incomplete")
        evidence = dict(
            closure=digest(graph),
            pins=pins,
            documents=health,
            examples=examples,
            versions={},
        )
        for name, pin in pins.items():
            if not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", pin):
                raise ValueError("invalid pin")
            rows = records(
                candidate.run(
                    "read_version", "show versions in agent " + t.ai + "." + name
                )
            )
            (current,) = [v for v in rows if str(v["is_default"]).lower() == "true"]
            import yaml

            expected = yaml.safe_load(
                candidate.text("agents/" + name.lower() + "/agent_spec.yaml")
            )
            if (
                current["name"] != pin
                or yaml.safe_load(current["agent_spec"]) != expected
            ):
                raise ValueError("import drift")
            evidence["versions"][name] = dict(query=cur.sfqid, spec=digest(expected))
        if t.env == "DEV":
            candidate.run("managed_mcp", candidate.text("lab/managed.sql"))
            evidence["managed"] = cur.sfqid
        for name, doc in (("deployment", evidence), ("graph", graph)):
            with (Path(folder) / (name + ".json")).open("x") as f:
                json.dump(doc, f, sort_keys=True)
        return evidence
    finally:
        failures = []
        for s in records(
            candidate.run(
                "cleanup_inventory", "show cortex search services in schema " + t.ai
            )
        ):
            fqn = t.ai + "." + s["name"]
            if fqn not in scopes:
                continue
            for kind in ("indexing", "serving"):
                if s[kind + "_state"] != "SUSPENDED":
                    try:
                        candidate.run(
                            "suspend_" + kind,
                            "alter cortex search service " + fqn + " suspend " + kind,
                        )
                    except Exception:
                        failures.append((fqn, kind))
        if failures:
            raise RuntimeError("verify service suspension", failures)
