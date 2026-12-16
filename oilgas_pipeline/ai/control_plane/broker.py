"""Delegation into one reviewed dataset. A portal JWT is never a Snowflake token."""

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import stat

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from ai.control_plane.api import Unauthenticated
from ai.control_plane.trust import HEX, ROOT, read, signed, decode
from ai.release.snapshot import digest

SERVICES = dict(
    active="OILGAS_PROD_CONSUMER",
    canary="OILGAS_PROD_CONSUMER",
    validation="OILGAS_VALIDATOR",
)
PERSONAS = {"structured": "OILGAS_STRUCTURED_ONLY", "documents": "OILGAS_DOCS_ONLY"}
RESOURCES = {"investigation", "documents", "mcp", "structured"}
LIMITED = {
    "structured": {"structured"},
    "documents": {"operations", "knowledge", "completions"},
}


def private_path(name, *, directory=False):
    path = Path(os.environ["OILGAS_" + name])
    resolved = path.resolve(strict=True)
    if (
        not path.is_absolute()
        or path != resolved
        or path.is_symlink()
        or resolved.is_relative_to(ROOT.parent)
        or not (resolved.is_dir() if directory else resolved.is_file())
    ):
        raise PermissionError("private binding")
    if os.name == "posix":
        for item in (resolved,) if directory else (resolved, resolved.parent):
            info = item.stat()
            if info.st_uid not in (0, getattr(os, "geteuid")()) or info.st_mode & (
                stat.S_IRWXG | stat.S_IRWXO
            ):
                raise PermissionError("private binding permissions")
    return resolved


@dataclass(frozen=True)
class Delegate:
    subject: str
    tenant: str
    persona: str
    lane: str
    policy: str

    @property
    def actor(self):
        return PERSONAS.get(self.persona, SERVICES[self.lane])

    def permits(self, resource):
        if resource not in RESOURCES:
            raise PermissionError("resource")
        # Restricted users cannot run a full native agent with the broker's role.
        # Even a narrower caller-selected hint cannot widen this permission.
        return self.persona == "full"


def policy(reader, seal, lane):
    payload = signed(
        read(private_path("BROKER_POLICY")),
        reader.owner,
        "broker-policy",
        reader.account,
    )
    if (
        set(payload)
        != {
            "seal",
            "issuer",
            "audience",
            "keys",
            "subjects",
            "revoked",
            "fresh_seconds",
            "token_seconds",
            "retention_seconds",
        }
        or payload["seal"] != seal
        or not re.fullmatch(HEX, seal)
        or not payload["issuer"]
        or not payload["audience"]
        or not payload["keys"]
        or lane not in SERVICES
        or not all(
            re.fullmatch(HEX, v)
            and v
            not in {
                reader.owner,
                reader.validator,
                os.environ["OILGAS_CUSTODIAN_PUBLIC"],
                os.getenv("OILGAS_PROMOTER_PUBLIC"),
                os.getenv("OILGAS_CONSUMER_PUBLIC"),
            }
            for v in payload["keys"].values()
        )
        or not all(
            type(payload[k]) is int and payload[k] > 0
            for k in ("fresh_seconds", "token_seconds", "retention_seconds")
        )
        or not all(re.fullmatch(HEX, k) for k in payload["revoked"])
        or not payload["subjects"]
    ):
        raise PermissionError("broker authorization")
    tenants = set()
    for key, v in payload["subjects"].items():
        if (
            not re.fullmatch(HEX, key)
            or set(v) != {"tenant", "persona", "lanes"}
            or not v["tenant"]
            or v["persona"] not in {*PERSONAS, "full"}
            or not v["lanes"]
            or not set(v["lanes"]) <= set(SERVICES)
            or "canary" in v["lanes"]
            and "active" in v["lanes"]
        ):
            raise PermissionError("principal grant")
        tenants.add(v["tenant"])
    if len(tenants) != 1:
        raise PermissionError("one reviewed tenant per broker release")
    return payload


def authenticate(raw, rules, lane, operation):
    """One pinned issuer, audience and account policy. Ignore no privilege claims."""
    try:
        header = jwt.get_unverified_header(raw)
        if (
            set(header) != {"alg", "typ", "kid"}
            or header["typ"] != "at+jwt"
            or header["alg"] != "EdDSA"
        ):
            raise ValueError
        key = rules["keys"][header["kid"]]
        fields = {
            "sub",
            "iss",
            "aud",
            "iat",
            "nbf",
            "exp",
            "jti",
            "tenant",
            "lane",
            "operation",
        }
        claims = jwt.decode(
            raw,
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)),
            algorithms=["EdDSA"],
            audience=rules["audience"],
            issuer=rules["issuer"],
            options={"require": sorted(fields), "strict_aud": True},
        )
        for segment, expected in zip(raw.split(".")[:2], (header, claims)):
            if decode(jwt.utils.base64url_decode(segment.encode())) != expected:
                raise ValueError
        if (
            set(claims) != fields
            or not all(type(claims[k]) is int for k in ("iat", "nbf", "exp"))
            or not claims["iat"]
            <= claims["nbf"]
            < claims["exp"]
            <= claims["iat"] + rules["token_seconds"]
            or not claims["sub"]
            or not claims["jti"]
        ):
            raise ValueError
    except (
        jwt.InvalidTokenError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        raise Unauthenticated from None
    subject = digest([claims["iss"], claims["sub"]])
    grant = rules["subjects"].get(subject)
    if (
        not grant
        or lane not in grant["lanes"]
        or lane != claims["lane"]
        or claims["tenant"] != grant["tenant"]
        or claims["operation"] != operation
        or set(rules["revoked"]) & {subject, digest(claims["jti"]), key}
    ):
        raise PermissionError("unauthorized delegation")
    return Delegate(subject, grant["tenant"], grant["persona"], lane, digest(rules))


def fresh(reader, owner, observed, lane, operation, rules):
    envelope = read(private_path("FRESHNESS"))
    state = signed(envelope, reader.validator, "live-state", reader.account)
    start, end = (
        datetime.fromisoformat(envelope["body"][k]) for k in ("issued", "expires")
    )
    cfg = owner["expected"]["runtime"]
    if (
        (end - start).total_seconds() > rules["fresh_seconds"]
        or state["lane"] != lane
        or state["operation"] != operation
        or state["seal"] != owner["seal"]
        or state["seal"] != rules["seal"]
        or state["inventory"] != digest(owner)
        or state["binding"] != digest(rules)
        or state["grants"] != observed["grants"]
        or state["versions"] != digest(observed["versions"])
        or state["commit"] != cfg["build_commit"]
        or state["serving"] != cfg["serving"]
        or state["external"] != cfg["external"]
        or not state["endpoint"]
        or not all(
            re.fullmatch(HEX, state[k]) for k in ("privileges", "probe", "native")
        )
        or not re.fullmatch(r"[a-f0-9-]{36}", state["query"])
    ):
        raise PermissionError("stale or detached live readback")
    return state
