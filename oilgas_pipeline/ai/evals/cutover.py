"""Drive the local registry against observed DuckDB release data with simulated agent endpoints."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from ai.control_plane.registry import Registry
from ai.evals.replay import RELEASES, observe
from ai.release.snapshot import digest
from ai.ci.semantic import Target
from ai.ci.render import render


def drill():
    expected = {r: observe(r) for r in RELEASES}

    def inspect(r):
        data = observe(r)
        target = Target("DEV", r)
        spec = render(target)
        nodes = {}

        def add(name, kind, definition, deps):
            nodes[target.ai + "." + name] = {
                "kind": kind,
                "definition": definition,
                "grants": ["fixture"],
                "version": "VERSION$2",
                "default": "VERSION$2",
                "depends": [target.ai + "." + d for d in deps],
            }

        add("GOLD", "data", data["source"], [])
        add("KNOWLEDGE", "corpus", data["corpus"], [])
        agents = [
            path.split("/")[1]
            for path in spec
            if path.startswith("agents/")
            and "_agent/" in path
            and "toolset" not in path
        ]
        for agent in agents:
            add(
                agent,
                "agent",
                digest(spec["agents/" + agent + "/agent_spec.yaml"]),
                ["GOLD", "KNOWLEDGE"],
            )
        add(
            "MASTER_ORCHESTRATOR",
            "agent",
            digest(spec["agents/master_orchestrator/agent_spec.yaml"]),
            agents,
        )
        return dict(
            id=r,
            namespace=target.ai,
            source=data["source"],
            corpus=data["corpus"],
            artifacts=digest(spec),
            nodes=nodes,
            ready=True,
            sealed=True,
            documents=data["documents"],
        )

    class Route:
        current = None

        def get(self):
            return self.current

        def set(self, rid):
            self.current = rid

        def smoke(self, rid):
            return rid == self.current and observe(self.current) == expected[rid]

    def gate(r):
        actual = observe(r)
        return {
            "ratio": actual["ratio"] == expected["R0001"]["ratio"],
            "report": actual["report"] == expected["R0001"]["report"],
            "data": actual == expected[r],
        }

    with TemporaryDirectory() as tmp:
        route = Route()
        reg = Registry(
            Path(tmp) / "control.db",
            inspect,
            route,
            gate,
            {"cases": ["ratio", "report", "data"]},
        )
        try:
            for i, r in enumerate(RELEASES):
                reg.seal(r, inspect(r))
                reg.attest(r)
                reg.switch("publish" + r, RELEASES[i - 1] if i else None, r)
            for old, new in [("R0003", "R0002"), ("R0002", "R0001")]:
                t = perf_counter()
                reg.switch("restore" + new, old, new, rollback=True)
                if reg.active() != new or not route.smoke(new):
                    raise ValueError("restoration failure")
                print(old, "to", new, "local seconds", round(perf_counter() - t, 3))
            reg.revoke(expected["R0003"]["reference"])
            try:
                reg.switch("revoked", "R0001", "R0003", rollback=True)
            except ValueError as e:
                if str(e) != "revocation" or reg.active() != "R0001":
                    raise
                print("Revoked revision denied. Local R0001 remains active.")
            else:
                raise ValueError("revoked release accepted")
        finally:
            reg.db.close()


if __name__ == "__main__":
    drill()
