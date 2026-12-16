"""Compare the same DEV graph on three delivery paths. Preserve historical thin probes."""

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


def schema(t, path):
    if t.env != "DEV" or path not in PATHS or t.release == "R0001":
        raise PermissionError("lab")
    return t.db + "." + path + "_" + t.release


def comparison_views(t):
    from ai.knowledge.succession import REPLACEMENTS

    if t.env != "DEV":
        raise PermissionError("DEV comparison only")
    return tuple(sorted(views(t))) if t.release in REPLACEMENTS else ("SV01", "SV06")


def views_for(t, path):
    target = schema(t, path)
    resources = views(t)
    return [
        resources[k]["ddl"].replace(t.ai + ".", target + ".")
        for k in comparison_views(t)
    ]


def specs(t, path):
    target = schema(t, path)
    if len(comparison_views(t)) > 2:
        # All paths use identical Search, stage and custom tool dependencies.
        # Only the newly created agents, toolsets and semantic resources move.
        from ai.knowledge.succession import SOURCE, CORPUS
        from ai.release.package import package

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


def install(c, t, path):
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
    expected = specs(t, path)
    if existing - set(expected):
        raise PermissionError("unexpected deployment")
    for name, body in expected.items():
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
