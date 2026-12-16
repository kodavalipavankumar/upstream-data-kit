"""Independent supplement receipts. Neither the builder nor the harness sees the case file here."""

from datetime import datetime
from hashlib import sha256
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from ai.release.snapshot import digest, canonical


def policy(harness, public):
    if not re.fullmatch("[0-9a-f]{64}", harness) or len(public) != 32:
        raise PermissionError("unbound validator or custodian")
    return digest(
        dict(harness=harness, custodian=sha256(public).hexdigest(), protocol="blind-v1")
    )


def verify(receipt, manifest, harness, primary):
    if not receipt or set(receipt) != {
        "public",
        "commitment",
        "signature",
        "validation",
        "countersignature",
    }:
        raise PermissionError("independent custodian required")
    public = bytes.fromhex(receipt["public"])
    key = Ed25519PublicKey.from_public_bytes(public)
    commitment = receipt["commitment"]
    result = receipt["validation"]
    key.verify(bytes.fromhex(receipt["signature"]), canonical(commitment))
    key.verify(bytes.fromhex(receipt["countersignature"]), canonical(result))
    if (
        set(commitment) != {"case_root", "count", "frozen_at", "protocol"}
        or commitment["protocol"] != "blind-v1"
        or type(commitment["count"]) is not int
        or commitment["count"] < 1
        or not re.fullmatch("[a-f0-9]{64}", commitment["case_root"])
        or set(result)
        != {"commitment", "harness", "manifest", "executions", "started_at"}
        or result["commitment"] != digest(commitment)
        or result["harness"] != harness
        or result["manifest"] != manifest
    ):
        raise PermissionError("blind evidence scope")
    start = datetime.fromisoformat(result["started_at"])
    frozen = datetime.fromisoformat(commitment["frozen_at"])
    if not start.tzinfo or not frozen.tzinfo or frozen >= start:
        raise ValueError("supplement not frozen before execution")
    executions = result["executions"]
    if (
        not isinstance(executions, list)
        or len(executions) != commitment["count"]
        or any(
            set(e) != {"request_id", "score", "evidence", "case_hash"}
            or e["score"] != "PASS"
            or not re.fullmatch("[a-f0-9]{64}", e["evidence"])
            or not re.fullmatch("[a-f0-9]{64}", e["case_hash"])
            or not re.fullmatch("[a-f0-9-]{32,36}", e["request_id"])
            for e in executions
        )
    ):
        raise PermissionError("unscored supplement")
    ids = {e["request_id"] for e in executions}
    cases = {e["case_hash"] for e in executions}
    if (
        len(ids) != len(executions)
        or len(cases) != len(executions)
        or ids.intersection(primary)
        or digest(sorted(cases)) != commitment["case_root"]
    ):
        raise PermissionError("duplicate or substituted supplement")
    return policy(harness, public)
