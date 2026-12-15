"""Full candidate construction from an isolated namespace and approved originals."""

from pathlib import Path
from time import monotonic, sleep
import json
import re

from ai.ci.render import read
from ai.release.snapshot import digest
from ops.session import records
from ops.augmented import search
from ops.validation import example_queries


def reviewed(cur, t, checksum, as_of):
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
        graph, pins = candidate.deploy_full(artifacts, corpus, ready)
        if set(health) != set(docs) or set(pins) != set(graph["agents"]):
            raise ValueError("deployment incomplete")
        evidence = dict(
            closure=digest(graph), pins=pins, documents=health, examples={}, versions={}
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
        for key, sql in example_queries(t).items():
            (n,) = candidate.run(key, "select count(*) from (" + sql + ")").fetchone()
            if n <= 0:
                raise ValueError("empty semantic view " + key)
            evidence["examples"][key] = dict(rows=n, query=cur.sfqid)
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
