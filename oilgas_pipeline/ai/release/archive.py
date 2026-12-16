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
                raise ValueError("unstable member")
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
    from ai.knowledge.succession import REPLACEMENTS

    target = Target(manifest["environment"], manifest["release"])
    role = "OILGAS_RELEASE_OWNER" if target.env == "PROD" else "OILGAS_DEV_AUTHOR"
    cur.execute("use secondary roles none")
    if (
        cur.execute("select current_role()").fetchone() != (role,)
        or target.release not in REPLACEMENTS
        or manifest["state"] != "PACKAGED"
    ):
        raise PermissionError("custodian")
    receipt = inspect(directory, manifest)
    destination = f"{target.db}.OPS.SEALED_{target.release}"
    source = f"{target.db}.OPS.WORK_{target.release}"
    for kind, hashes in (("source", "inputs"), ("rendered", "rendered")):
        readback(cur, f"@{source}/{kind}", manifest[hashes])
    cur.execute(f"CREATE STAGE {destination} ENCRYPTION=(TYPE='SNOWFLAKE_SSE')")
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
    from ai.knowledge.succession import REPLACEMENTS

    target = Target(manifest["environment"], manifest["release"])
    stage = f"{target.db}.OPS.SEALED_{target.release}"
    owner = "OILGAS_RELEASE_OWNER" if target.env == "PROD" else "OILGAS_DEV_AUTHOR"
    reader = "OILGAS_PROD_DEPLOY" if target.env == "PROD" else "OILGAS_DEV_CI"
    if (
        admin.role != "ACCOUNTADMIN"
        or target.release not in REPLACEMENTS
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

    if rights() != {(owner, "OWNERSHIP")}:
        raise PermissionError("stage owner or grants")
    admin.sql(f"GRANT READ ON STAGE {stage} TO ROLE {reader}")
    granted = admin.cur.sfqid
    if rights() != {(owner, "OWNERSHIP"), (reader, "READ")}:
        raise PermissionError("stage read verification")
    return dict(proof, grant=granted, verified=admin.cur.sfqid)
