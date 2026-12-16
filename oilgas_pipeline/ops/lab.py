"""Compare the same DEV graph on three delivery paths. Preserve historical thin probes."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import yaml
from ai.ci.render import render
from ai.ci.semantic import views
from ai.release.snapshot import digest, sha
from ops.session import sf, records

PATHS = ("MANUAL", "SQLJOB", "DBTJOB")
AGENTS = ("VOLVE_AGENT", "FRACFOCUS_AGENT", "MASTER_ORCHESTRATOR")


def dev_review(manifest):
    """Use a single DEV authority, never a partial override of a PROD review."""
    from ai.knowledge.authorization import for_manifest

    if manifest["environment"] != "DEV":
        raise PermissionError("DEV review only")
    dedicated = {
        k.replace("OILGAS_DEV_", "OILGAS_", 1): v
        for k, v in os.environ.items()
        if k.startswith("OILGAS_DEV_REVIEW_")
    }
    return for_manifest(manifest, env=dedicated or None)


def schema(t, path):
    if t.env != "DEV" or path not in PATHS or t.release == "R0001":
        raise PermissionError("lab")
    return t.db + "." + path + "_" + t.release


def comparison_views(t):
    from ai.knowledge.succession import REPLACEMENTS

    if t.env != "DEV":
        raise PermissionError("DEV comparison only")
    if int(t.release[1:]) > 8:
        from ai.knowledge.authorization import future

        future(t)
        if len(views(t)) != 18:
            raise ValueError("incomplete comparison scope")
        return tuple(sorted(views(t)))
    return tuple(sorted(views(t))) if t.release in REPLACEMENTS else ("SV01", "SV06")


def views_for(t, path):
    target = schema(t, path)
    resources = views(t)
    return [
        resources[k]["ddl"].replace(t.ai + ".", target + ".")
        for k in comparison_views(t)
    ]


def specs(t, path, manifest=None):
    target = schema(t, path)
    if len(comparison_views(t)) > 2:
        # All paths use identical Search, stage and custom tool dependencies.
        # Only the newly created agents, toolsets and semantic resources move.
        from ai.knowledge.succession import SOURCE, CORPUS
        from ai.release.package import package

        if int(t.release[1:]) > 8:
            from ai.release.package import sha_bytes

            if not manifest or (manifest["environment"], manifest["release"]) != (
                "DEV",
                t.release,
            ):
                raise PermissionError("approved DEV candidate required")
            review = dev_review(manifest)
            docs = render(t, native_skills=True, ontology=review["ontology"])
            expected = {
                p: v
                for p, v in manifest["rendered"].items()
                if p.endswith("/agent_spec.yaml")
            }
            if (
                not expected
                or {
                    p: sha_bytes(v.encode())
                    for p, v in docs.items()
                    if p.endswith("/agent_spec.yaml")
                }
                != expected
            ):
                raise PermissionError("unmatched comparison agents")
        else:
            docs, _ = package(t, SOURCE, "2026-12-15", thin=False, corpus=CORPUS)
        local_names = {v["name"] for v in views(t).values()}
        local_names.update(
            t.ai + "." + key.split("/")[1].upper()
            for key in docs
            if key.endswith("/agent_spec.yaml")
        )
        output = {}
        for key, data in docs.items():
            if not key.endswith("/agent_spec.yaml"):
                continue
            # Rewrite logical mappings in orchestration instructions as well as
            # tool resources. Do not rebind shared Search or function references.
            for name in sorted(local_names, key=len, reverse=True):
                data = data.replace(name, target + "." + name.split(".")[-1])
            obj = yaml.safe_load(data)
            if any(n in data for n in local_names):
                raise ValueError("mixed comparison bindings")
            output[key.split("/")[1].upper()] = yaml.safe_dump(
                obj, sort_keys=False, allow_unicode=True
            )
        return dict(
            sorted(
                output.items(),
                key=lambda pair: (
                    pair[0] in {"MASTER_ORCHESTRATOR", "TOOLSET_AGENT"},
                    pair[0],
                ),
            )
        )
    docs = render(t, thin=True, model="claude-haiku-4-5")
    return {
        a: docs["agents/" + a.lower() + "/agent_spec.yaml"].replace(
            t.ai + ".", target + "."
        )
        for a in AGENTS
    }


def install(c, t, path, *, manifest=None, hold=None):
    """Commit a base, changed response instruction and verified recovery of the base."""
    dest = schema(t, path)
    role = "OILGAS_DEV_CI" if path == "MANUAL" else "OILGAS_DEV_COMPARE"
    if c.execute("select current_role(),current_user()").fetchone() != (
        role,
        role + "_SVC",
    ):
        raise PermissionError("identity")
    result = {}
    existing = {x["name"] for x in records(c.execute("show agents in schema " + dest))}
    if int(t.release[1:]) > 8:
        if hold is None:
            raise PermissionError("unreserved comparison")
        hold.check()
    expected = specs(t, path, manifest)
    if existing - set(expected):
        raise PermissionError("unexpected deployment")
    for name, body in expected.items():
        if hold is not None:
            hold.check()
        start = monotonic()
        agent = dest + "." + name
        if "$$" in body:
            raise ValueError("specification")
        if name not in existing:
            c.execute("create agent " + agent + " from specification $$" + body + "$$")

        def versions():
            return records(c.execute("show versions in agent " + agent))

        rows = versions()
        if any(r["name"] in (None, "LIVE") for r in rows) or {
            r["name"] for r in rows
        } == {"VERSION$1"}:
            c.execute("alter agent " + agent + " commit")

        def select(spec):
            matches = [
                r["name"]
                for r in versions()
                if r["name"] not in (None, "LIVE", "VERSION$1")
                and yaml.safe_load(r["agent_spec"]) == yaml.safe_load(spec)
            ]
            if not matches:
                with TemporaryDirectory() as d:
                    f = Path(d) / "agent_spec.yaml"
                    f.write_bytes(spec.encode())
                    folder = "@" + dest + ".ARTIFACTS/" + name + "/" + sha(f) + "/"
                    c.execute(
                        "put '"
                        + f.resolve().as_uri()
                        + "' "
                        + folder
                        + " auto_compress=false overwrite=false"
                    ).fetchall()
                    receipt = Path(d) / "receipt"
                    receipt.mkdir()
                    c.execute(
                        "get " + folder + f.name + " '" + receipt.as_uri() + "/'"
                    ).fetchall()
                    if sha(receipt / f.name) != sha(f):
                        raise ValueError("artifact drift")
                    c.execute("alter agent " + agent + " add version from " + folder)
                matches = [
                    r["name"]
                    for r in versions()
                    if r["name"] not in (None, "LIVE", "VERSION$1")
                    and yaml.safe_load(r["agent_spec"]) == yaml.safe_load(spec)
                ]
            (pin,) = matches
            if not pin.removeprefix("VERSION$").isdigit() or not pin.startswith(
                "VERSION$"
            ):
                raise ValueError("pin")
            c.execute("alter agent " + agent + " set default_version = '" + pin + "'")
            (current,) = [
                r for r in versions() if str(r["is_default"]).lower() == "true"
            ]
            if current["name"] != pin or yaml.safe_load(
                current["agent_spec"]
            ) != yaml.safe_load(spec):
                raise ValueError("version drift")
            return dict(version=pin, spec=digest(spec), query=c.sfqid)

        proof = {"baseline": select(body)}
        if name == "VOLVE_AGENT":
            obj = yaml.safe_load(body)
            obj["instructions"]["orchestration"] += (
                " Always identify the reporting period beside every oil volume."
            )
            try:
                proof["changed"] = select(
                    yaml.safe_dump(obj, sort_keys=False, allow_unicode=True)
                )
                try:
                    c.execute(
                        "alter agent "
                        + agent
                        + " set default_version = 'VERSION$999999'"
                    )
                except sf.Error as e:
                    if e.errno != 99163 or not e.sfqid:
                        raise
                    proof["failure"] = [e.errno, e.sfqid]
                else:
                    raise PermissionError("invalid version accepted")
            finally:
                proof["recovered"] = select(body)
            if proof["recovered"]["version"] != proof["baseline"]["version"]:
                raise ValueError("recovery")
        proof["seconds"] = round(monotonic() - start, 3)
        print(path, name, proof, flush=True)
        result[name] = proof
    return result


def validator_grants(t, manifest):
    """Exact DEV readback privileges. These do not make the reader a deployment role."""
    from ai.knowledge.authorization import future

    future(t)
    for prefix in (*PATHS, "SQL", "DBT", "AI"):
        ns = t.db + "." + prefix + "_" + t.release
        yield "USAGE", "SCHEMA", ns
        for v in views(t).values():
            yield "SELECT", "SEMANTIC VIEW", ns + "." + v["name"].split(".")[-1]
        if prefix in PATHS:
            for name in specs(t, prefix, manifest):
                for privilege in ("MONITOR", "USAGE"):
                    yield privilege, "AGENT", ns + "." + name


def _delivery(t, manifest, local, *, run=None, hold=None, records=None):
    """Replay against typed local facts or read Snowflake as the independent DEV validator.

    Semantic readback covers the three delivery paths, their approved DEV base
    and the two control builds. The three app paths intentionally share the
    release-scoped DEV Gold, stage, tools and Search. No restore claim.
    """
    import re
    from ai.ci.full import verified_queries
    from ai.control_plane.qualification import identifier
    from ai.evals.runtime import typed
    from ai.knowledge.authorization import future
    from ai.release.verify import _normalize
    from ops.verified_examples import reference, compare, EXAMPLES

    future(t)
    if (
        t.env != "DEV"
        or manifest["environment"] != "DEV"
        or manifest["release"] != t.release
    ):
        raise PermissionError("delivery scope")
    if run is not None:
        if (
            records is not None
            or run.role != "OILGAS_DEV_VALIDATOR"
            or run.user != run.role + "_SVC"
        ):
            raise PermissionError("independent comparison reader")
        hold.check()
        run.sql("alter session set use_cached_result=false")
    reads = {}
    queries = set()

    def observe(key, sql):
        if run is not None:
            hold.check()
            rows = run.sql(sql).fetchall()
            row = dict(
                sql=digest(sql),
                query=run.cur.sfqid,
                rows=[[typed(v) for v in record] for record in rows],
            )
        else:
            row = records[key]
        query = row["query"]
        if (
            not row["rows"]
            or not identifier(query)
            or query in queries
            or row["sql"] != digest(sql)
        ):
            raise ValueError("invalid readback")
        queries.add(query)
        reads[key] = row
        return row["rows"]

    examples = verified_queries(t)
    if set(examples) != set(EXAMPLES) or len(comparison_views(t)) != 18:
        raise ValueError("incomplete example inventory")
    references = {k: local.execute(reference(t, k)).fetchall() for k in EXAMPLES}
    resources = views(t)
    for prefix in (*PATHS, "SQL", "DBT", "AI"):
        ns = t.db + "." + prefix + "_" + t.release
        for k, v in resources.items():
            name = ns + "." + v["name"].split(".")[-1]
            ((ddl,),) = observe(
                prefix + "/ddl/" + k,
                "select get_ddl('SEMANTIC VIEW','" + name + "',true)",
            )
            if _normalize(ddl) != _normalize(v["ddl"].replace(t.ai + ".", ns + ".")):
                raise ValueError("semantic drift")
        for k, statement in examples.items():
            actual = observe(
                prefix + "/example/" + k, statement.replace(t.ai + ".", ns + ".")
            )
            if not compare(k, references[k], actual):
                raise ValueError("independent fact mismatch")
        if prefix in PATHS:
            for name, expected in specs(t, prefix, manifest).items():
                key = prefix + "/agent/" + name
                sql = "show versions in agent " + ns + "." + name
                if run is not None:
                    hold.check()
                    (entry,) = [
                        r
                        for r in run.rows(sql)
                        if str(r["is_default"]).lower() == "true"
                    ]
                    row = dict(
                        query=run.cur.sfqid,
                        sql=digest(sql),
                        version=entry["name"],
                        spec=entry["agent_spec"],
                    )
                else:
                    row = records[key]
                if (
                    not identifier(row["query"])
                    or row["query"] in queries
                    or row["sql"] != digest(sql)
                    or not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", row["version"])
                    or yaml.safe_load(row["spec"]) != yaml.safe_load(expected)
                ):
                    raise ValueError("agent delivery drift")
                queries.add(row["query"])
                reads[key] = row
    if records is not None and set(records) != set(reads):
        raise ValueError("unrelated delivery readback")
    return reads


def delivery(manifest, *, run=None, hold=None, after=None):
    """Produce or replay the private validator envelope for all deployed delivery paths."""
    import os
    from datetime import datetime, timezone
    import duckdb
    from ai.ci.semantic import Target
    from ai.control_plane.inventory import _sign, _key, roots
    from ai.control_plane.qualification import instant
    from ai.control_plane.trust import signed, read, atomic
    from ops.protected import private

    t = Target("DEV", manifest["release"])
    account = os.environ["OILGAS_LOCATOR"]
    path = private("DELIVERY_OBSERVATION")
    with duckdb.connect(str(private("DEV_REFERENCE_DB")), read_only=True) as local:
        if run is not None:
            if path.exists():
                raise FileExistsError("existing delivery receipt")
            started = datetime.now(timezone.utc).isoformat()
            rows = _delivery(t, manifest, local, run=run, hold=hold)
            payload = dict(
                manifest=digest(manifest),
                started=started,
                reader=run.role,
                records=rows,
                lease=hold.id,
                completed=datetime.now(timezone.utc).isoformat(),
            )
            hold.check()
            receipt = _sign(
                _key("validator", roots()),
                "delivery-observation",
                account,
                os.environ["OILGAS_DELIVERY_EXPIRES"],
                payload,
            )
            atomic(path, receipt)
        receipt = read(path)
        payload = signed(receipt, roots()["validator"], "delivery-observation", account)
        if (
            payload["manifest"] != digest(manifest)
            or payload["reader"] != "OILGAS_DEV_VALIDATOR"
            or not payload["lease"]
            or not instant(payload["started"])
            <= instant(payload["completed"])
            <= instant(receipt["body"]["issued"])
            or after is not None
            and instant(payload["started"]) <= after
        ):
            raise PermissionError("wrong or stale DEV deployment")
        _delivery(t, manifest, local, records=payload["records"])
    return digest(receipt)
