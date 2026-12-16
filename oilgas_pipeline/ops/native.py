"""Isolated SQL and native dbt lab against the runner-built DEV Gold snapshot."""

from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import os
import re
import yaml
from ai.ci.semantic import views
from ops.lab import comparison_views
from ai.release.snapshot import sha, digest
from ops.session import HERE


def project(t):
    if t.env != "DEV":
        raise PermissionError("DEV comparison")
    scope = {
        "type": "snowflake",
        "user": "session",
        "account": "session",
        "database": t.db,
        "schema": "DBT_" + t.release,
        "warehouse": "OILGAS_DEV_QUERY_WH",
        "role": "OILGAS_DEV_CI",
        "threads": 2,
    }
    files = {
        "profiles.yml": yaml.safe_dump(
            {"checklab": {"target": "dev", "outputs": {"dev": scope}}}
        ),
        "dbt_project.yml": yaml.safe_dump(
            {
                "name": "checklab",
                "version": "1.0.0",
                "profile": "checklab",
                "config-version": 2,
            }
        ),
        "macros/semantic_view.sql": (
            HERE / "dbt/macros/materializations/semantic_view.sql"
        ).read_text(),
    }
    resources = views(t)
    for key in comparison_views(t):
        v = resources[key]
        name = v["name"].split(".")[-1]
        # Freeze the evaluated refs to the same release Gold as the SQL probe.
        definition = v["ddl"].removeprefix("create semantic view " + v["name"] + " ")
        files["models/" + name.lower() + ".sql"] = (
            "{{ config(materialized='semantic_view') }}\n"
            + definition.replace(v["name"], "{{ this }}")
        )
    return files


def _publish(run, t, hold, version):
    """Create once. Reconcile existing uploads and project history before any retry."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise PermissionError("exact permitted dbt runtime required")
    if run.role != "OILGAS_DEV_CI" or run.user != run.role + "_SVC":
        raise PermissionError("DEV builder required")
    files = project(t)
    schema = t.db + ".DBT_" + t.release
    stage = "@" + schema + ".ARTIFACTS/" + digest(files) + "/"
    obj = schema + ".NATIVE_" + t.release
    hold.check()
    if run.rows("list " + stage) or run.rows("show dbt projects in schema " + schema):
        raise ValueError("reconcile existing native deployment")
    with TemporaryDirectory() as tmp:
        for rel, content in files.items():
            hold.check()
            p = Path(tmp) / rel
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(content.encode())
            path = stage + ("" if "/" not in rel else rel.split("/")[0] + "/")
            run.sql(
                f"put '{p.as_uri()}' {path} auto_compress=false overwrite=false"
            ).fetchall()
            dest = Path(tmp) / "readback"
            dest.mkdir(exist_ok=True)
            run.sql(f"get {stage}{rel} '{dest.as_uri()}/'").fetchall()
            if sha(dest / p.name) != sha(p):
                raise ValueError("native input drift")
    if len(run.rows("list " + stage)) != len(files):
        raise ValueError("unexpected staged input")
    run.sql(f"create dbt project {obj} from '{stage}' dbt_version='{version}'")
    created = run.cur.sfqid
    hold.check()
    response = run.sql(
        f"execute dbt project {obj} args='build --target dev'"
    ).fetchall()
    if not response or not created or not run.cur.sfqid:
        raise ValueError("missing native build observation")
    return dict(
        project=obj,
        version=version,
        inputs=digest(files),
        created=created,
        query=run.cur.sfqid,
        output=digest(response),
    )


def builder(run, t, manifest, hold, attempt):
    from ops.allowance import lease
    from ops.lab import install
    from ops.protected import private
    from ai.control_plane.trust import atomic

    if run.role != "OILGAS_DEV_CI" or run.user != run.role + "_SVC":
        raise PermissionError("wrong builder")
    path = private("DEV_NATIVE_BUILD")
    version = os.environ["OILGAS_NATIVE_DBT_VERSION"]
    if path.exists():
        raise FileExistsError("existing native receipt, use observe")
    results = {}
    for prefix in ("MANUAL", "SQL"):
        ns = t.db + "." + prefix + "_" + t.release
        for view in views(t).values():
            hold.check()
            name = view["name"].split(".")[-1]
            if not any(
                r["name"] == name
                for r in run.rows("show semantic views in schema " + ns)
            ):
                run.sql(view["ddl"].replace(t.ai + ".", ns + "."))
                results[ns + "." + name] = run.cur.sfqid
    agents = install(run.cur, t, "MANUAL", manifest=manifest, hold=hold)
    hold.check()
    with lease(
        "native-" + t.release, "native_dbt", binding=manifest["commit"], attempt=attempt
    ) as native:
        run.deadline = min(hold.deadline, native.deadline)
        build = _publish(run, t, native, version)
    hold.check()
    value = dict(
        candidate=digest(manifest),
        manual=results,
        agents=agents,
        native=build,
        lease=native.id,
    )
    atomic(path, value)
    return digest(value)


def sense_usage(run, t, hold):
    """Meter visibility is independent from entitlement, publication and activation.

    During phased rollout use the documented CoCo /sense or Snowsight
    /context-builder UI to inspect accessible scope and build state. Export
    through CoCo only after owner approval of the permanent domain binding.
    A billing row cannot activate the portable glossary as native ontology.
    https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-sense/business-ontology
    https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-sense/monitor-builds-and-usage
    """
    from ai.knowledge.authorization import future

    future(t)
    if run.role != "OILGAS_COST_READER":
        raise PermissionError("independent cost reader")
    hold.check()
    rows = run.sql(
        """select cortex_sense_id,build_id,model_name,consumption_type,
                     min(start_time),max(end_time),sum(tokens),sum(token_credits)
                 from snowflake.account_usage.cortex_sense_usage_history
                 where usage_hour>=dateadd('day',-30,current_timestamp())
                   and metadata:database_name::varchar=%s and metadata:schema_name::varchar in (%s,%s)
                 group by 1,2,3,4 order by 1,2,3,4""",
        params=(t.db, "AI_" + t.release, "KNOWLEDGE_" + t.release),
    ).fetchall()
    hold.check()
    if not run.cur.sfqid or any(
        not row[0] or not row[1] or row[-1] is None or row[-1] < 0 for row in rows
    ):
        raise ValueError("unverified Sense observation")
    return dict(
        query=run.cur.sfqid,
        role=run.role,
        environment=t.env,
        release=t.release,
        window_days=30,
        history="OBSERVED" if rows else "NO_MATCHING_ROWS",
        publication="UNKNOWN",
        entitlement="UNKNOWN",
        builds=len({(r[0], r[1]) for r in rows}),
        metered_credits=str(sum(r[-1] for r in rows)) if rows else None,
        observation=digest(rows),
        hold=hold.id,
    )


def _sense(t, manifest, attempt):
    from ops.allowance import lease
    from ops.session import session
    from ops.protected import private
    from ai.control_plane.trust import atomic

    destination = private("SENSE_OBSERVATION")
    if destination.exists():
        raise FileExistsError("existing usage evidence")
    with (
        lease(
            "sense-" + t.release, "monitor", binding=manifest["commit"], attempt=attempt
        ) as hold,
        session() as run,
    ):
        run.deadline = hold.deadline
        run.switch("COST_READER")
        run.sql("use warehouse OILGAS_DEV_QUERY_WH")
        data = sense_usage(run, t, hold)
        atomic(destination, data)
    print("Sense metering only", digest(data))


def main():
    """After compare bootstrap run build. After managed read grants run observe.

    build uses OILGAS_DEV_CI_CONNECTION and OILGAS_NATIVE_DBT_VERSION.
    observe uses OILGAS_DEV_VALIDATOR_CONNECTION, OILGAS_DEV_REFERENCE_DB,
    OILGAS_DELIVERY_OBSERVATION and OILGAS_DELIVERY_EXPIRES. replay uses
    no connection. Every operation validates the protected DEV candidate.
    """
    from ai.ci.semantic import Target
    from ai.control_plane.trust import read
    from ai.knowledge.authorization import future
    from ops.lab import dev_review
    from ai.release.verify import reader_session
    from ai.release.package import sources
    from ops.lab import delivery
    from ops.protected import private

    p = argparse.ArgumentParser(description=main.__doc__)
    p.add_argument("operation", choices=("build", "observe", "replay", "sense"))
    p.add_argument("candidate")
    p.add_argument("--attempt", type=int, default=1)
    args = p.parse_args()
    m = read(private("COMPARISON_BUNDLE") / "candidate.json")
    t = Target("DEV", m["release"])
    future(t)
    if (
        digest(m) != args.candidate
        or m["environment"] != "DEV"
        or m["inputs"] != sources()
    ):
        raise PermissionError("unrelated candidate")
    dev_review(m)
    if args.operation == "sense":
        return _sense(t, m, args.attempt)
    if args.operation == "replay":
        print("offline delivery", delivery(m))
        return
    actor = "dev_ci" if args.operation == "build" else "dev_validator"
    op = "delivery-" + args.operation + "-" + t.release
    with reader_session(actor, op, m, args.attempt) as (run, hold):
        if args.operation == "build":
            print("builder", builder(run, t, m, hold, args.attempt))
        else:
            print("readback", delivery(m, run=run, hold=hold))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(
            "Delivery check stopped (" + type(error).__name__ + ")"
        ) from None
