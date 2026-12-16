"""Execute grounded development investigations in a deployed candidate as an isolated validator."""

import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import yaml
from ai.ci.semantic import Target
from ai.orchestration.contracts import mapped_water, production, incident
from ai.orchestration.investigation import Investigation
from ai.release.snapshot import canonical, digest
from ops.campaign import grants, objects, search_owner, serving
from ops.limits import warehouse, Budget
from ops.runtime import principal
from ops.session import Run, OUT, sf, session


def execute(
    admin,
    budget,
    folder,
    expected,
    operation,
    question,
    *,
    lateral=None,
    year=None,
    report=None,
):
    if (
        not re.fullmatch("[a-z0-9_-]{1,28}", operation)
        or sum(x is not None for x in (lateral, year, report)) > 1
    ):
        raise ValueError("choose one investigation scope")
    cfg = json.loads((folder / "candidate.json").read_bytes())
    deployment = json.loads((folder / "deployment.json").read_bytes())
    graph = json.loads((folder / "graph.json").read_bytes())
    t = Target("DEV", cfg["release"])
    if (
        cfg["environment"] != "DEV"
        or cfg["release"] == "R0001"
        or digest(cfg) != expected
        or deployment["closure"] != digest(graph)
        or graph["release"] != t.release
        or graph["commit"] != cfg["commit"]
    ):
        raise PermissionError("candidate mismatch")
    roles = (
        ("FRACFOCUS_AGENT", "HFTS2_AGENT") if lateral is not None else ("VOLVE_AGENT",)
    )
    if report is not None:
        roles = ("VOLVE_AGENT", "DOCUMENTS_AGENT")
    auto = year is None and lateral is None and report is None
    assets = {}
    if graph.get("capability_digest"):
        for key, path in (
            ("capabilities", "knowledge/capabilities.json"),
            ("ontology", "knowledge/ontology.json"),
        ):
            raw = (folder / "rendered" / path).read_bytes()
            item = json.loads(raw)
            if (
                canonical(item) != raw
                or digest(item) != cfg["rendered"][path]
                or digest(item) != graph["definitions"][path]
            ):
                raise PermissionError("changed planning asset")
            assets[key] = item
        if (
            digest(assets["capabilities"]) != graph["capability_digest"]
            or graph["review_digest"] != cfg["config"]["review_digest"]
        ):
            raise PermissionError("planning asset drift")
        assets.update(
            candidate=cfg,
            capability_digest=graph["capability_digest"],
            review_digest=graph["review_digest"],
        )
    elif int(t.release[1:]) > 8:
        raise PermissionError("missing planning assets")
    if auto and assets:
        roles = tuple(
            sorted(assets["capabilities"]["agents"].keys() & deployment["pins"].keys())
        )
    elif auto:
        from ai.orchestration.explicit import ALLOWED

        roles = tuple(sorted(ALLOWED))
    pins = {k: deployment["pins"][k] for k in roles}
    specs = {}
    for name in pins:
        path = "agents/" + name.lower() + "/agent_spec.yaml"
        raw = (folder / "rendered" / path).read_bytes()
        from hashlib import sha256

        if sha256(raw).hexdigest() != cfg["rendered"][path]:
            raise PermissionError("changed specification")
        specs[name] = yaml.safe_load(raw)
    permissions = [
        ("USAGE", "SCHEMA", t.schema(s)) for s in ("AI", "MART", "KNOWLEDGE")
    ]
    if assets:
        permissions.extend(
            ("SELECT", "TABLE", t.schema("KNOWLEDGE") + "." + name)
            for name in ("KNOWLEDGE_DOC_SOURCE", "COMPLETIONS_DOC_SOURCE")
        )
        permissions.append(
            ("SELECT", "VIEW", t.schema("KNOWLEDGE") + ".APPROVED_DOCUMENT_REVISIONS")
        )
    evidence = OUT / (operation + ".json")
    if evidence.exists():
        raise FileExistsError(operation)
    with (
        grants(admin, t, permissions + list(objects(t, pins))) as rights,
        search_owner(admin, t) as owner,
        principal(admin, "DEV_VALIDATOR") as (v, key),
        serving(owner, t, budget, operation),
        warehouse(admin, budget, operation, "DEV_AUTHOR", 310),
    ):
        v.deadline = admin.deadline
        manifest = dict(
            namespace=t.ai,
            release=t.release,
            principal=v.role + "_SVC",
            role=v.role,
            data=cfg["source"],
            corpus=cfg["corpus"],
            versions=pins,
            grants=rights,
            scopes=["structured", "operations", "completions", "knowledge"]
            if assets
            else ["structured"],
            **assets,
        )

        @contextmanager
        def fresh():
            c = sf.connect(
                account=os.environ["SNOWFLAKE_ACCOUNT"],
                user=manifest["principal"],
                role=v.role,
                private_key=key,
                enable_server_session_keep_alive_auto_detection=False,
                warehouse="OILGAS_DEV_QUERY_WH",
                login_timeout=15,
                network_timeout=100,
                session_parameters={
                    "QUERY_TAG": "OILGAS_DEV_PLAN",
                    "STATEMENT_TIMEOUT_IN_SECONDS": 85,
                    "STATEMENT_QUEUED_TIMEOUT_IN_SECONDS": 8,
                },
            )
            try:
                r = Run(c)
                r.role = v.role
                r.deadline = v.deadline
                yield r
            finally:
                c.close()

        def auth(r, scope):
            if scope != manifest:
                return False
            for name, pin in pins.items():
                rows = r.rows("show versions in agent " + t.ai + "." + name)
                live = [x for x in rows if str(x["is_default"]).lower() == "true"]
                if (
                    len(live) != 1
                    or live[0]["name"] != pin
                    or yaml.safe_load(live[0]["agent_spec"]) != specs[name]
                ):
                    return False
            return True

        def reserve(kind, sub):
            budget.reserve(
                operation + "-" + kind + "-" + sub + "-" + os.urandom(3).hex(),
                "inference",
                100 if kind == "planning" else 350,
                feature=kind,
                binding=cfg["commit"],
            )

        engine = Investigation(t, manifest, fresh, auth, reserve)
        engine.check(v)
        bridge = None
        proof = {}
        if lateral is not None:
            contracts, bridge, proof = mapped_water(v, t, lateral)
        elif report is not None:
            contracts, proof = incident(
                v,
                t,
                cfg["corpus"],
                cfg["config"]["as_of"],
                *report,
                candidate=assets.get("candidate"),
            )
        elif year is not None:
            contracts = {"VOLVE_AGENT": production(t, year)}
        result = None
        try:
            result = asyncio.run(
                engine.ask(question, cfg["config"]["as_of"])
                if auto
                else engine.execute(question, contracts, bridge=bridge)
            )
            return result
        finally:
            with evidence.open("xb") as f:
                f.write(
                    canonical(
                        dict(
                            question=digest(question),
                            manifest=digest(manifest),
                            candidate=expected,
                            bridge=proof,
                            receipts=engine.receipts,
                            result=result,
                        )
                    )
                )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("bundle", type=Path)
    ap.add_argument("manifest_sha256")
    ap.add_argument("operation")
    ap.add_argument("meter", type=Path, help="verified receipt prefix")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--lateral")
    group.add_argument("--year", type=int)
    group.add_argument("--report", nargs=3, metavar=("WELL", "DAY", "PHRASE"))
    args = ap.parse_args()
    question = input("Development question (no protected prompts) > ")
    b = Budget.from_trial(str(args.meter) + "-0.json", str(args.meter) + "-5.json")
    with session() as admin:
        result = execute(
            admin,
            b,
            args.bundle,
            args.manifest_sha256,
            args.operation,
            question,
            lateral=args.lateral,
            year=args.year,
            report=args.report,
        )
        print(result["status"], result["calls"], result["request"])
        if result["status"] != "OK":
            raise SystemExit(1)


if __name__ == "__main__":
    main()
