"""Deliver only fixed dbt and build receipts. Encrypt before PUT, never export profiles."""

import base64
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ai.ci.semantic import ROOT
from ai.release.snapshot import canonical, digest
from ops.session import records

DBT = ("manifest.json", "run_results.json")
REPORTS = ("deployment.json", "graph.json", "dbt-inventory.json")


def _aead(sender, recipient, aad):
    shared = sender.exchange(X25519PublicKey.from_public_bytes(recipient))
    return AESGCM(
        HKDF(
            algorithm=SHA256(), length=32, salt=aad, info=b"oilgas/dbt-handoff-v1"
        ).derive(shared)
    )


def encode(payload, identity, recipient):
    if set(payload) != set(DBT + REPORTS):
        raise ValueError("only fixed dbt evidence may be handed off")
    for data in payload.values():
        if not isinstance(json.loads(data), dict):
            raise ValueError("dbt evidence format")
    aad = bytes.fromhex(identity)
    sender = X25519PrivateKey.generate()
    nonce = os.urandom(12)
    raw = canonical(
        {k: base64.b64encode(data).decode("ascii") for k, data in payload.items()}
    )
    cipher = _aead(sender, recipient, aad).encrypt(nonce, raw, aad)
    return sender.public_key().public_bytes_raw() + nonce + cipher


def decode(packet, identity, key):
    aad = bytes.fromhex(identity)
    raw = _aead(key, packet[:32], aad).decrypt(packet[32:44], packet[44:], aad)
    unpacked = json.loads(raw)
    if set(unpacked) != set(DBT + REPORTS) or canonical(unpacked) != raw:
        raise ValueError("unexpected dbt receipt")
    return {k: base64.b64decode(data, validate=True) for k, data in unpacked.items()}


def owner_key(identity, *, create=False):
    # The owner runner keeps this per-release recipient key outside the evidence
    # share. Only the public key is written to the owner-controlled stage comment.
    root = Path(os.environ["OILGAS_OWNER_SIGNING_FILE"]).resolve(strict=True).parent
    if root.is_relative_to(ROOT.parent) or not re.fullmatch("[0-9a-f]{64}", identity):
        raise PermissionError("protected recipient directory")
    path = root / ("dbt-" + identity + ".key")
    if create and not path.exists():
        with os.fdopen(
            os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as f:
            f.write(X25519PrivateKey.generate().private_bytes_raw())
    if path.is_symlink() or not path.is_file():
        raise PermissionError("missing owner recipient")
    return X25519PrivateKey.from_private_bytes(path.read_bytes())


def destination(cur, t):
    rows = records(cur.execute("show stages in schema " + t.db + ".OPS"))
    (row,) = [r for r in rows if r["name"] == "SEALED_" + t.release]
    if row["owner"] != "OILGAS_RELEASE_OWNER" or not re.fullmatch(
        "receipt-v1:[0-9a-f]{64}", row["comment"] or ""
    ):
        raise PermissionError("missing protected handoff")
    return bytes.fromhex(row["comment"].split(":")[1])


def upload(candidate, dbt_path, folder):
    t = candidate.t
    if t.env != "PROD":
        raise PermissionError("production handoff")
    identity = digest(candidate.manifest)
    payload = {
        k: ((dbt_path if k in DBT else folder) / k).read_bytes() for k in DBT + REPORTS
    }
    blob = encode(payload, identity, destination(candidate.cur, t))
    dest = candidate.stage + "/handoff/"
    with TemporaryDirectory() as tmp:
        local = Path(tmp) / (identity + ".bin")
        local.write_bytes(blob)
        if candidate.run("empty_handoff", "list " + dest).fetchall():
            raise PermissionError("handoff exists")
        candidate.run(
            "put_handoff",
            "put '"
            + local.as_uri()
            + "' "
            + dest
            + " auto_compress=false overwrite=false",
        ).fetchall()
        check = Path(tmp) / "received"
        check.mkdir()
        candidate.run(
            "check_handoff", "get " + dest + local.name + " '" + check.as_uri() + "/'"
        ).fetchall()
        if (check / local.name).read_bytes() != blob:
            raise PermissionError("handoff integrity")


def fetch(run, t, manifest, directory, dbt):
    from ai.release.verify import verify

    identity = digest(manifest)
    key = owner_key(identity)
    if destination(run.cur, t) != key.public_key().public_bytes_raw():
        raise PermissionError("recipient drift")
    name = identity + ".bin"
    dest = f"@{t.db}.OPS.WORK_{t.release}/handoff/"
    with TemporaryDirectory() as tmp:
        if len(run.rows("list " + dest)) != 1:
            raise ValueError("ambiguous delivery")
        run.sql("get " + dest + name + " '" + Path(tmp).as_uri() + "/'").fetchall()
        payload = decode((Path(tmp) / name).read_bytes(), identity, key)
    dbt.mkdir(mode=0o700, parents=True, exist_ok=True)
    for k, data in payload.items():
        path = (dbt if k in DBT else directory) / k
        if path.is_symlink() or path.exists() and path.read_bytes() != data:
            raise PermissionError("delivery collision")
        if not path.exists():
            with path.open("xb") as f:
                f.write(data)
    verified, graph, _ = verify(directory, dbt)
    if verified != manifest:
        raise PermissionError("wrong release delivered")
    return digest(graph)
