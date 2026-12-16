"""Independent signed observations and build identity for the trusted control plane."""

from datetime import datetime, timezone
import ast
from functools import lru_cache
from hashlib import sha256
import os
import tempfile
from pathlib import Path
import json
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from ai.release.snapshot import canonical, digest

HEX = r"[0-9a-f]{64}"
ROOT = Path(__file__).resolve().parents[2]


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous JSON")
        result[key] = value
    return result


def invalid(value):
    raise ValueError("non-finite JSON")


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


def read(path):
    path = Path(path)
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > 32 * 1024 * 1024
    ):
        raise PermissionError("invalid envelope")
    return decode(path.read_bytes())


def atomic(path, value):
    """Create an immutable private receipt, making partial writes invisible."""
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(canonical(value))
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def signed(envelope, key, kind, audience, *, now=None):
    if (
        not isinstance(envelope, dict)
        or envelope.keys() != {"body", "signature"}
        or not re.fullmatch(HEX, key)
    ):
        raise PermissionError("untrusted envelope")
    body = envelope["body"]
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
        bytes.fromhex(envelope["signature"]), canonical(body)
    )
    if (
        body.keys()
        != {"version", "purpose", "audience", "issued", "expires", "payload"}
        or body["version"] != "oilgas/1"
        or body["purpose"] != kind
        or body["audience"] != audience
    ):
        raise PermissionError("wrong signing context")
    start, end = (datetime.fromisoformat(body[k]) for k in ("issued", "expires"))
    if (
        not start.tzinfo
        or not end.tzinfo
        or not start <= (now or datetime.now(timezone.utc)) < end
    ):
        raise PermissionError("expired or not yet valid")
    return body["payload"]


@lru_cache(maxsize=256)
def _dependencies(rel, source):
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(n.name for n in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = ".".join(Path(rel).parts[: -node.level]) if node.level else ""
            mod = ".".join(filter(None, (base, node.module)))
            modules.update([mod, *(mod + "." + n.name for n in node.names)])
    children = set()
    for mod in modules:
        parts = mod.split(".")
        if parts[0] not in {"ai", "ops", "oilgas"} or "*" in parts:
            continue
        children.add(Path(*parts).with_suffix(".py"))
        children.update(
            Path(*parts[:i], "__init__.py") for i in range(1, len(parts) + 1)
        )
    return frozenset(children)


def component_manifests(root=ROOT):
    """Entrypoints plus local imports, pinned data and dependency locks per component."""
    result = {}
    groups = {
        "control": (
            "ai/control_plane/*.py",
            "ai/control_plane/*.sql",
            "ops/serving.sql",
            "ops/freshness.py",
            "ops/isolation.py",
            "ops/custody.py",
            "ops/account.py",
            "ops/lifecycle.py",
            "ops/release_action.py",
            "ops/delivery.py",
            "ai/release/*.py",
        ),
        "harness": (
            "ai/evals/*.py",
            "ai/evals/*.yaml",
            "ai/evals/*.jsonl",
            "ops/traces.py",
            "ops/comparisons.py",
            "ops/experiments.py",
            "ops/protected.py",
            "ops/validation.py",
            "ops/qualification.py",
            "ops/blind.py",
            "ops/usage.py",
            "ops/observe.py",
            "ops/measure.py",
            "ops/metering.py",
            "ai/control_plane/blind.py",
            "ai/control_plane/qualification.py",
        ),
        "serving": (
            "ai/client.py",
            "ai/orchestration/*.py",
            "ai/control_plane/*.py",
            "ai/mcp/*.py",
            "ai/knowledge/*.py",
            "ai/ci/*.py",
            "ai/release/*.py",
            "ops/portal.py",
            "ops/serving_worker.py",
            "ai/control_plane/*.yaml",
            "ops/allowance.py",
            "ai/tools/*.yaml",
            "ai/agents/*.yaml",
            "requirements.txt",
            "requirements.lock",
            "ai/orchestration/*.yaml",
        ),
        "connector": (
            "mcp_worker/worker.js",
            "mcp_worker/tools.json",
            "mcp_worker/package-lock.json",
            "mcp_worker/wrangler.toml",
            "ai/mcp/*.py",
        ),
    }
    imports = {}
    content = {}
    base = root.resolve(strict=True)
    checked = set()
    modules = {
        p.relative_to(root)
        for group in ("ai", "ops", "oilgas")
        for p in (root / group).rglob("*.py")
    }
    for name, patterns in groups.items():
        files = {}
        todo = {
            p
            for pattern in (*patterns, "requirements.lock")
            for p in root.glob(pattern)
        }
        while todo:
            path = todo.pop()
            rel = path.relative_to(root).as_posix()
            if rel in files:
                continue
            if path not in content:
                if path.parent not in checked:
                    if path.parent.resolve(strict=True) != (base / rel).parent:
                        raise ValueError("untrusted import directory")
                    checked.add(path.parent)
                if path.is_symlink():
                    raise ValueError("untrusted component")
                content[path] = path.read_bytes()
            source = content[path]
            files[rel] = sha256(source).hexdigest()
            if path.suffix != ".py":
                continue
            if path not in imports:
                imports[path] = {
                    root / child
                    for child in _dependencies(rel, source)
                    if child in modules
                }
            todo.update(imports[path])
        if not files:
            raise ValueError("missing component")
        result[name] = files
    return result


def builds(root=ROOT):
    return {name: digest(files) for name, files in component_manifests(root).items()}


def runtime(graph, expected):
    """Bind non-dbt deployment state into the immutable control definition."""
    cfg = expected["runtime"]
    required = {
        "control",
        "serving",
        "harness",
        "connector",
        "policy",
        "capabilities",
        "ontology",
        "review",
        "model",
        "external",
        "build_commit",
        "paths",
        "candidate_archive",
    }
    if (
        set(cfg) != required
        or not re.fullmatch("[a-f0-9]{40}", cfg["build_commit"])
        or any(
            not re.fullmatch(HEX, cfg[k])
            for k in required - {"paths", "build_commit", "model"}
        )
        or not re.fullmatch("[a-z0-9._-]{1,100}", cfg["model"])
    ):
        raise PermissionError("incomplete runtime binding")
    if (
        datetime.now(timezone.utc).date().isoformat() > graph["review_expires"]
        or expected["review_expires"] != graph["review_expires"]
        or cfg["ontology"] != graph["definitions"]["knowledge/ontology.json"]
    ):
        raise PermissionError("invalid review or ontology")
    if (
        cfg["review"] != graph["review_digest"]
        or cfg["capabilities"] != graph["capability_digest"]
    ):
        raise PermissionError("authorization mismatch")
    if (
        not cfg["paths"]
        or not set(cfg["paths"]) <= {"DIRECT", "MULTI", "KNOWLEDGE", "ROUTER", "MIXED"}
        or len(cfg["paths"]) != len(set(cfg["paths"]))
    ):
        raise PermissionError("topology scope")
    return cfg


class AttestedReader:
    """Only a trusted owner defines a deployment. A separate validator observes it."""

    def __init__(self, directory, owner_key, validator_key, account):
        if owner_key == validator_key or not all(
            re.fullmatch(HEX, k) for k in (owner_key, validator_key)
        ):
            raise PermissionError("separate trust roots required")
        self.directory = Path(directory).resolve(strict=True)
        self.owner = owner_key
        self.validator = validator_key
        self.account = account

    def load(self, seal, *, installed=ROOT):
        if not re.fullmatch(HEX, seal):
            raise ValueError("release hash")
        folder = (self.directory / seal).resolve(strict=True)
        if not folder.is_relative_to(self.directory):
            raise PermissionError("release path")
        owner = signed(
            read(folder / "owner.json"), self.owner, "inventory", self.account
        )
        validator = signed(
            read(folder / "validator.json"), self.validator, "readback", self.account
        )
        if (
            owner["seal"] != seal
            or validator["seal"] != seal
            or validator["inventory"] != digest(owner)
        ):
            raise PermissionError("unrelated observations")
        graph, expected = owner["graph"], owner["expected"]
        cfg = runtime(graph, expected)
        if (
            digest(owner["candidate"]) != cfg["candidate_archive"]
            or digest(owner["candidate"]["inputs"]) != graph["inputs"]
            or owner["candidate"]["config"] != graph["config"]
            or owner["candidate"]["commit"] != graph["commit"]
            or cfg["build_commit"] != graph["commit"]
        ):
            raise PermissionError("candidate substitution")
        components = builds() if installed == ROOT else builds(installed)
        if any(cfg[k] != v for k, v in components.items()):
            raise PermissionError("component drift")
        for k in ("capabilities", "ontology", "policy", "external"):
            if digest(owner[k]) != cfg[k]:
                raise PermissionError("contract drift")
        return owner, validator["observed"]
