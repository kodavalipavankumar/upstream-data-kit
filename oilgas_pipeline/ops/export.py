"""Validate the Git index or all reachable history without a second checkout."""

import argparse
import io
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
# These PDFs belong in Git only. Pin each path to its reviewed Git blob so
# replacements require review and binary documents stay out of the source ZIP.
DOCUMENT_BLOBS = {
    "oilgas_pipeline/docs/Agent-DevOps-on-Snowflake-Architecture-Brief.pdf": b"766ffe633c698d2322d9cd16667b9b2e1fe5c469",
    "oilgas_pipeline/docs/Snowflake-AI-Systems-Version-Control-Brief.pdf": b"4d368f079c679a1fc6fa4387cec5a8c30e21d3ff",
    "oilgas_pipeline/docs/Snowflake_Agent_Architecture_Proposal_Management_v2.pdf": b"ddce92e261bddfa40fcb9a5c9a88eea0e0f23d49",
    "oilgas_pipeline/docs/Snowflake_Agent_Architecture_Proposal_Management_v3.pdf": b"882984a09fb7cc4f376d4382ea3bac6fd12b67c3",
}
FORBIDDEN = re.compile(
    r"(?i)(?:[a-z]:[\\/]|/)(?:users|home)[\\/]|github_pat_[a-z0-9_]{20,}|"
    r"gh[pousr]_[a-z0-9]{20,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.(?:com|net|org)\b|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"(?:https?://)[^/\s:]+:[^/\s]+@|(?:token|password|secret)\s*[:=]\s*"
    r"['\"][A-Za-z0-9+_/.=-]{18,}|eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{15,}"
)
ALLOWED = re.compile(
    r"\.git(?:ignore|attributes)|README\.md|\.github/workflows/[\w-]+\.yml|"
    r"pipelines/[\w-]+\.yml|download_kit/(?:(?:tests/)?\w+\.py|catalog\.json|source_notes\.json)|"
    r"oilgas_pipeline/(?:\w+\.py|requirements\.(?:txt|lock)|config\.toml|"
    r"(?:ops|oilgas|tests|schema_design)/(?:\w+/)*\w+\.py|ops/\w+\.sql|"
    r"schema_design/results/keys\.json|tests/fixtures/synthetic_documents/[\w/-]+\.txt|"
    r"docs/implementation/\w+\.(?:py|sql)|docs/architecture/SYSTEM_ARCHITECTURE\.md|"
    r"docs/runbooks/(?:OPERATIONS|RELEASE_WORKERS)\.md|sql/[\w-]+\.sql|"
    r"mcp_worker/(?:[\w.-]+\.(?:js|ps1)|package(?:-lock)?\.json|tools\.json|wrangler\.toml|README\.md)|"
    r"dbt/(?:(?:seeds|models|tests|macros)/[\w./-]+\.(?:yml|yaml|sql|csv)|"
    r"(?:dbt_project|profiles|packages|package-lock)\.yml)|"
    r"ai/(?:README\.md|skills/[\w-]+/SKILL\.md|[\w./-]+\.(?:json|py|yml|yaml|sql|j2)|evals/cases\.jsonl))"
)


def git(*args, data=None):
    return subprocess.check_output(["git", *args], cwd=ROOT, input=data)


def private_terms():
    path = ROOT / ".local/private-terms.txt"
    terms = path.read_text(encoding="utf8").splitlines() if path.is_file() else []
    for key in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PRIVATE_KEY_PATH"):
        value = os.environ.get(key)
        if value and len(value) > 6:
            terms.append(value)
    return [s.casefold() for s in terms if s]


def scan(name, data, terms):
    text = data.decode("utf-8-sig")
    folded = text.casefold()
    if "\0" in text or FORBIDDEN.search(text) or any(s in folded for s in terms):
        raise ValueError("Possible private content in " + name)
    if name.endswith("/evals/cases.jsonl"):
        for case in map(json.loads, text.splitlines()):
            if case["split"] == "holdout" and "question" in case:
                raise ValueError("Protected question in evaluation catalog")


def check_paths(paths):
    for name in paths:
        if not ALLOWED.fullmatch(name) or ".." in name.split("/"):
            raise ValueError("Unexpected source path " + name)
    ignored = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin", "-z"],
        cwd=ROOT,
        input=b"".join(p.encode() + b"\0" for p in paths),
        stdout=subprocess.PIPE,
    )
    if ignored.returncode != 1:
        raise ValueError(
            "Ignored or unverifiable source paths " + str(ignored.stdout[:160])
        )


def objects(ids):
    stream = io.BytesIO(
        git("cat-file", "--batch", data=b"".join(i + b"\n" for i in ids))
    )
    for expected in ids:
        oid, kind, size = stream.readline().split()
        if oid != expected or int(size) > 2_000_000:
            raise ValueError("Unexpected or oversized object")
        data = stream.read(int(size))
        if stream.read(1) != b"\n":
            raise ValueError("Truncated Git object")
        yield kind, data


def reviewed_document(name, oid):
    if name not in DOCUMENT_BLOBS:
        return False
    if oid != DOCUMENT_BLOBS[name]:
        raise ValueError("Unreviewed document revision " + name)
    return True


def indexed_sources():
    """Map tracked source paths to Git object IDs, validating separate PDFs."""
    paths = {}
    for record in git("ls-files", "--stage", "-z").rstrip(b"\0").split(b"\0"):
        meta, name = record.split(b"\t", 1)
        mode, oid, stage = meta.split()
        if mode != b"100644" or stage != b"0":
            raise ValueError("Unexpected mode or unresolved index")
        path = name.decode()
        if not reviewed_document(path, oid):
            paths[path] = oid
    return paths


def checked_index():
    """Return exact staged bytes. The working tree may contain private inputs."""
    paths = indexed_sources()
    check_paths(paths)
    terms = private_terms()
    files = {}
    for name, (kind, data) in zip(paths, objects(paths.values()), strict=True):
        if kind != b"blob":
            raise ValueError("Source blob required")
        scan(name, data, terms)
        files[name] = data
    return files


def check_history():
    names = set(
        git("log", "--all", "--format=", "--name-only", "-z").decode().split("\0")
    )
    check_paths(names - {""} - DOCUMENT_BLOBS.keys())
    records = []
    for line in git("rev-list", "--objects", "--all").splitlines():
        oid, _, name = line.partition(b" ")
        if not reviewed_document(name.decode(), oid):
            records.append((oid, name))
    terms = private_terms()
    count = 0
    for (_, name), (kind, data) in zip(
        records, objects([r[0] for r in records]), strict=True
    ):
        if kind == b"blob":
            scan(name.decode(), data, terms)
            count += 1
        elif kind in (b"commit", b"tag"):
            scan("Git message", data.partition(b"\n\n")[2], terms)
    print("Checked", count, "historical blobs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--index", action="store_true", help="check staged sources (default)"
    )
    parser.add_argument(
        "--history", action="store_true", help="check reachable commits"
    )
    args = parser.parse_args()
    if args.index or not args.history:
        print("Checked", len(checked_index()), "indexed sources")
    if args.history:
        check_history()
