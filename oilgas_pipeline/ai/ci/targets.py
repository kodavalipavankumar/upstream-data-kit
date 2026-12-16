"""Check dbt namespace resolution offline. Does not connect to Snowflake."""

import json
import os
from pathlib import Path
import subprocess
import sys

DBT = Path(__file__).resolve().parents[2] / "dbt"


def verify(manifest, target, suffix):
    counts = {}
    for node in manifest["nodes"].values():
        if node["resource_type"] not in {"model", "seed"}:
            continue
        group = node["fqn"][1]
        counts[group] = counts.get(group, 0) + 1
        db, schema = node["database"], node["schema"]
        if target != "local":
            expected = (
                "OILGAS_SILVER_" if group == "silver" else "OILGAS_GOLD_"
            ) + target.upper()
            if db != expected:
                raise ValueError((node["name"], db, expected))
        base = node["config"]["schema"] or "MART"
        if schema != base + suffix:
            raise ValueError((node["name"], schema, base + suffix))
    for folder in ("silver", "gold"):
        actual = {
            node["original_file_path"].replace("\\", "/")
            for node in manifest["nodes"].values()
            if node["resource_type"] == "model" and node["fqn"][1] == folder
        }
        expected = {
            p.relative_to(DBT).as_posix()
            for p in (DBT / "models" / folder).rglob("*.sql")
        }
        if not expected or actual != expected or counts[folder] != len(expected):
            raise ValueError("incomplete " + folder + " model set")
    for src in manifest["sources"].values():
        if (
            src["source_name"] == "review"
            and target != "local"
            and src["database"] != "OILGAS_GOLD_" + target.upper()
        ):
            raise ValueError("foreign knowledge source")
    if any(
        x["database"] != "OILGAS_BRONZE"
        for x in manifest["sources"].values()
        if x["source_name"] != "review"
    ):
        raise ValueError("unapproved source")
    return counts


def run():
    from ai.knowledge.succession import REPLACEMENTS, SOURCE, CORPUS

    for target, role, key, value, suffix in [
        ("local", "", "release_id", "", ""),
        ("dev", "OILGAS_DEV_CI", "pr_id", "17", "_PR_17"),
        ("dev", "OILGAS_DEV_AUTHOR", "release_id", "R0001", "_R0001"),
        ("prod", "OILGAS_PROD_DEPLOY", "release_id", "R0002", "_R0002"),
        ("prod", "OILGAS_PROD_DEPLOY", "release_id", "R0007", "_R0007"),
        ("prod", "OILGAS_PROD_DEPLOY", "release_id", "R0008", "_R0008"),
        ("prod", "OILGAS_PROD_DEPLOY", "release_id", "R0009", "_R0009"),
        ("prod", "ACCOUNTADMIN", "release_id", "R0002", None),
        ("dev", "OILGAS_DEV_CI", "release_id", "R1;DROP", None),
        ("prod", "OILGAS_PROD_DEPLOY", "pr_id", "1", None),
    ]:
        out = "target/check_" + target + (suffix or "")
        env = dict(
            os.environ,
            SNOWFLAKE_ROLE=role,
            SNOWFLAKE_WAREHOUSE="OFFLINE",
            SNOWFLAKE_USER="OFFLINE",
            SNOWFLAKE_ACCOUNT="offline",
            SNOWFLAKE_PRIVATE_KEY_PATH="offline.p8",
            DBT_TARGET_PATH=out,
            DBT_SEND_ANONYMOUS_USAGE_STATS="false",
        )
        opts = {
            key: value,
            "as_of": "2026-12-14",
            "source_snapshot": "a" * 64,
            "enable_corpus": bool(suffix),
        }
        if value in REPLACEMENTS:
            opts.update(as_of="2026-12-15", source_snapshot=SOURCE)
        if value == "R0009":
            opts.update(
                as_of="2026-12-15",
                review_digest="f" * 64,
                approved_terms=["period", "water_cut"],
            )
        cmd = [
            str(
                Path(sys.executable).with_name("dbt.exe" if os.name == "nt" else "dbt")
            ),
            "parse",
            "--target",
            target,
            "--no-partial-parse",
            "--vars",
            json.dumps(opts),
        ]
        result = subprocess.run(
            cmd,
            cwd=DBT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if suffix is None:
            if not result.returncode or not any(
                err in result.stdout
                for err in ("outside approved mapping", "Invalid release")
            ):
                raise ValueError(result.stdout)
            print("rejected", target, role, value, flush=True)
        else:
            if result.returncode:
                raise ValueError(result.stdout)
            if value == "R0009":
                preview = json.loads((DBT / out / "manifest.json").read_bytes())
                (doc,) = [
                    n
                    for n in preview["nodes"].values()
                    if n["name"] == "approved_document_revisions"
                    and n["resource_type"] == "model"
                ]
                if doc["config"]["materialized"] != "view":
                    raise ValueError("unscoped review preview")
            elif target == "prod":
                from ai.release.closure import resolve
                from ai.ci.semantic import Target
                from ai.release.package import package

                files, manifest = package(
                    Target("PROD", value),
                    opts["source_snapshot"],
                    opts["as_of"],
                    thin=False,
                    corpus=CORPUS if value in REPLACEMENTS else "b" * 64,
                )
                graph = resolve(
                    files,
                    manifest,
                    json.loads((DBT / out / "manifest.json").read_bytes()),
                )
                if value in REPLACEMENTS:
                    if (
                        len([p for p in graph["definitions"] if p.startswith("skill/")])
                        != 17
                    ):
                        raise ValueError("incomplete native skill closure")
                print(
                    "PROD offline dependency closure",
                    len(graph["order"]),
                    graph["agents"],
                )
            print(
                target,
                suffix,
                verify(
                    json.loads(
                        (DBT / out / "manifest.json").read_text(encoding="utf8")
                    ),
                    target,
                    suffix,
                ),
                flush=True,
            )


if __name__ == "__main__":
    run()
