"""The same two specialists and router on the three isolated DEV delivery paths."""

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


def views_for(t, path):
    target = schema(t, path)
    return [
        views(t)[k]["ddl"].replace(t.ai + ".", target + ".") for k in ("SV01", "SV06")
    ]


def specs(t, path):
    target = schema(t, path)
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
    if existing - set(AGENTS):
        raise PermissionError("unexpected deployment")
    for name, body in specs(t, path).items():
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
