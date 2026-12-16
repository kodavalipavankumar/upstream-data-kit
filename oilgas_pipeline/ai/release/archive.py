"""Byte-exact deployment archive. Source members are copied by Native Git, rendered by PUT."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile, ZipInfo

from ai.ci.semantic import ROOT
from ai.release.snapshot import canonical, digest, sha
from ops.export import FORBIDDEN

UNSAFE = re.compile(
    r"(?i)(?:^|/)(?:\.{1,2}|evals?|tests_private|reports?|receipts?|\.git|validation)(?:/|$)|(?:holdout|golden_answers?|expected_answer|ground_truth|\.jsonl$|\.pem$|\.key$)"
)
CONTENT = re.compile(
    r"""(?i)["'](?:holdout|expected_answer|protected_question|validation_catalog|private_key|authorization_token|ground_truth)["']\s*:|(?i:bearer)\s+[a-zA-Z0-9.-]{24,}"""
)


def screen(path, data):
    if not re.fullmatch(
        r"[A-Za-z0-9_-][\w.-]*(?:/[\w.-]+)*", path, re.ASCII
    ) or UNSAFE.search(path):
        raise ValueError("prohibited archive path")
    raw = data.decode("utf8")
    if "\0" in raw or FORBIDDEN.search(raw) or CONTENT.search(raw):
        raise ValueError("contaminated deployment member")


def contents(directory, manifest):
    payload = {"manifest.json": canonical(manifest)}
    for prefix, root, key in (
        ("source", ROOT, "inputs"),
        ("rendered", directory / "rendered", "rendered"),
    ):
        for rel, pin in manifest[key].items():
            screen(rel, b"")
            src = root / rel
            if src.is_symlink() or not src.resolve().is_relative_to(root.resolve()):
                raise ValueError("invalid member")
            data = src.read_bytes()
            screen(rel, data)
            if sha256(data).hexdigest() != pin:
                raise ValueError("unstable member " + rel)
            payload[prefix + "/" + rel] = data
    if len(set(p.casefold() for p in payload)) != len(payload):
        raise ValueError("path collision")
    return payload


def archive(payload):
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        for name, data in sorted(payload.items()):
            screen(name, data)
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            z.writestr(info, data)
    return stream.getvalue()


def inspect(directory, manifest):
    directory = Path(directory)
    raw = archive(contents(directory, manifest))
    if (directory / "release.zip").read_bytes() != raw:
        raise ValueError("archive bytes differ")
    receipt = dict(
        archive=sha256(raw).hexdigest(),
        manifest=digest(manifest),
        commit=manifest["commit"],
        snapshot=manifest["source"],
        corpus=manifest["corpus"],
        environment=manifest["environment"],
        release=manifest["release"],
        config=digest(manifest["config"]),
        graph=digest(manifest["graph"]),
        sources=digest(manifest["inputs"]),
        rendered=digest(manifest["rendered"]),
    )
    if (directory / "archive.json").read_bytes() != canonical(receipt):
        raise ValueError("archive receipt")
    return receipt


def freeze(directory, manifest):
    raw = archive(contents(directory, manifest))
    with (directory / "release.zip").open("xb") as f:
        f.write(raw)
    receipt = dict(
        archive=sha(directory / "release.zip"),
        manifest=digest(manifest),
        commit=manifest["commit"],
        snapshot=manifest["source"],
        corpus=manifest["corpus"],
        environment=manifest["environment"],
        release=manifest["release"],
        config=digest(manifest["config"]),
        graph=digest(manifest["graph"]),
        sources=digest(manifest["inputs"]),
        rendered=digest(manifest["rendered"]),
    )
    with (directory / "archive.json").open("xb") as f:
        f.write(canonical(receipt))
    return inspect(directory, manifest)


def custody(cur, directory, manifest):
    """Separate owner session. Read back both trees after copying to a new owner-only stage."""
    from ai.release.delivery import readback
    from ai.ci.semantic import Target
    from ai.knowledge.authorization import future, for_manifest

    target = Target(manifest["environment"], manifest["release"])
    future(target)
    for_manifest(manifest)
    role = "OILGAS_RELEASE_OWNER" if target.env == "PROD" else "OILGAS_DEV_AUTHOR"
    cur.execute("use secondary roles none")
    if (
        cur.execute("select current_role()").fetchone() != (role,)
        or manifest["state"] != "PACKAGED"
    ):
        raise PermissionError("custodian")
    receipt = inspect(directory, manifest)
    destination = f"{target.db}.OPS.SEALED_{target.release}"
    source = f"{target.db}.OPS.WORK_{target.release}"
    for kind, hashes in (("source", "inputs"), ("rendered", "rendered")):
        readback(cur, f"@{source}/{kind}", manifest[hashes])
    comment = ""
    if target.env == "PROD":
        from ai.release.handoff import owner_key

        key = owner_key(digest(manifest), create=True)
        comment = (
            " COMMENT='receipt-v1:" + key.public_key().public_bytes_raw().hex() + "'"
        )
    from ops.session import records

    cur.execute(
        f"CREATE STAGE IF NOT EXISTS {destination} ENCRYPTION=(TYPE='SNOWFLAKE_SSE')"
        + comment
    )
    stages = records(cur.execute(f"show stages in schema {target.db}.OPS"))
    (stage,) = [x for x in stages if x["name"] == f"SEALED_{target.release}"]
    if (
        stage["owner"] != role
        or target.env == "PROD"
        and stage["comment"] != comment.split("'")[1]
    ):
        raise PermissionError("existing stage authority")
    existing = cur.execute(f"list @{destination}/").fetchall()
    if not existing:
        cur.execute(
            f"COPY FILES INTO @{destination}/ FROM @{source}/ DETAILED_OUTPUT=TRUE"
        ).fetchall()
    copy_id = cur.sfqid
    for kind, hashes in (("source", "inputs"), ("rendered", "rendered")):
        readback(cur, f"@{destination}/{kind}", manifest[hashes])
    if len(cur.execute(f"LIST @{destination}/").fetchall()) != len(
        manifest["inputs"]
    ) + len(manifest["rendered"]):
        raise PermissionError("extra sealed file")
    return dict(receipt, copy=copy_id, stage=destination)


def allow_stage_read(admin, directory, manifest, proof):
    """A managed schema grant belongs to its grant authority, separate from stage ownership."""
    from ai.ci.semantic import Target
    from ai.knowledge.authorization import future, for_manifest

    target = Target(manifest["environment"], manifest["release"])
    future(target)
    for_manifest(manifest)
    stage = f"{target.db}.OPS.SEALED_{target.release}"
    owner = "OILGAS_RELEASE_OWNER" if target.env == "PROD" else "OILGAS_DEV_AUTHOR"
    reader = "OILGAS_PROD_DEPLOY" if target.env == "PROD" else "OILGAS_DEV_CI"
    if (
        admin.role != "ACCOUNTADMIN"
        or proof.get("stage") != stage
        or not proof.get("copy")
        or proof != dict(inspect(directory, manifest), stage=stage, copy=proof["copy"])
    ):
        raise PermissionError("stage receipt")

    def rights():
        return {
            (x["grantee_name"], x["privilege"])
            for x in admin.rows("SHOW GRANTS ON STAGE " + stage)
        }

    granted_rights = rights()
    if granted_rights not in (
        {(owner, "OWNERSHIP")},
        {(owner, "OWNERSHIP"), (reader, "READ")},
    ):
        raise PermissionError("stage owner or grants")
    work = f"{target.db}.OPS.WORK_{target.release}"
    if not any(
        row["grantee_name"] == reader and row["privilege"] == "WRITE"
        for row in admin.rows("SHOW GRANTS ON STAGE " + work)
    ):
        raise PermissionError("builder custody ended")
    if (reader, "READ") not in granted_rights:
        admin.sql(f"GRANT READ ON STAGE {stage} TO ROLE {reader}")
    granted = admin.cur.sfqid
    if rights() != {(owner, "OWNERSHIP"), (reader, "READ")}:
        raise PermissionError("stage read verification")
    return dict(proof, grant=granted, verified=admin.cur.sfqid)


def main():
    """Independent stage custody between hosted runner phases."""
    import argparse
    import json
    import os
    from ai.ci.semantic import Target
    from ai.knowledge.authorization import future
    from ai.release.handoff import fetch
    from ai.release.package import package, write_bundle
    from ai.release.verify import reader_session
    from ops.allowance import lease
    from ops.session import session

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("action", choices=("prepare", "approve", "fetch"))
    p.add_argument("--dbt", type=Path)
    p.add_argument("--attempt", default=1, type=int)
    p.add_argument("--restored", action="store_true")
    args = p.parse_args()
    if bool(args.dbt) != (args.action == "fetch"):
        p.error("--dbt is the destination directory for fetch")
    for path in (args.directory, args.dbt):
        if path and (path.is_symlink() or path.resolve().is_relative_to(ROOT.parent)):
            raise PermissionError("private delivery storage required")
    env = os.environ
    t = Target(env["DEPLOY_ENV"], env["RELEASE_ID"])
    future(t)
    if t.env != "PROD" and args.action == "fetch":
        p.error("protected production handoff")
    files, manifest = package(
        t,
        env["SNAPSHOT"],
        env["AS_OF"],
        commit=env["REVIEWED_SHA"],
        corpus=env["CORPUS"],
        thin=False,
    )
    if not args.directory.exists():
        write_bundle(args.directory, files, manifest)
    else:
        if (args.directory / "candidate.json").read_bytes() != canonical(manifest):
            raise PermissionError("changed archive")
        inspect(args.directory, manifest)
    op = f"archive-{t.env}-{t.release}-{args.action}"
    proof = args.directory / "custody.json"
    if args.action == "approve":
        with (
            lease(
                op, "validation", binding=manifest["commit"], attempt=args.attempt
            ) as hold,
            session(
                restored_snapshot=manifest["source"] if args.restored else None
            ) as admin,
        ):
            admin.deadline = hold.deadline
            result = allow_stage_read(
                admin, args.directory, manifest, json.loads(proof.read_bytes())
            )
    else:
        actor = "owner" if t.env == "PROD" else "dev_author"
        with reader_session(actor, op, manifest, args.attempt) as (run, hold):
            hold.check()
            if args.action == "prepare":
                result = custody(run.cur, args.directory, manifest)
                from ai.control_plane.trust import atomic, read

                if not proof.exists():
                    atomic(proof, result)
                else:
                    saved = read(proof)
                    if saved != dict(result, copy=saved["copy"]):
                        raise PermissionError("archive receipt conflict")
                    result = saved
            else:
                result = dict(graph=fetch(run, t, manifest, args.directory, args.dbt))
    print(
        json.dumps(
            dict(action=args.action, manifest=digest(manifest), receipt=digest(result))
        )
    )


if __name__ == "__main__":
    main()
