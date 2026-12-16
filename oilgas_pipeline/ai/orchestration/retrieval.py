"""Verify scoped native Search citations against approved rows and original bytes."""

from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ai.knowledge.citations import check
from ai.release.snapshot import canonical, digest


def current(run, engine, scope, as_of):
    from ai.ci.full import serving_members

    m = engine.m
    if scope not in m["scopes"] or m["corpus"] in m.get("revoked", []):
        raise PermissionError("invalid search entitlement")
    docs = serving_members(
        run.cur, engine.t, m["corpus"], as_of, manifest=m.get("candidate")
    )
    valid = {}
    for row in docs:
        if row["scope"] != scope:
            continue
        if {row["doc"], row["revision"], row["content_hash"]}.intersection(
            m.get("revoked", [])
        ):
            raise PermissionError("unavailable search member")
        valid[row["doc"]] = row
    if not valid:
        raise PermissionError("no approved members")
    return valid


def _original(run, target, address, receipt):
    if not re.fullmatch(r"[0-9a-f]{64}/[A-Za-z0-9_-][a-zA-Z0-9_.-]*", address):
        raise ValueError("unsafe address")
    with TemporaryDirectory() as tmp:
        run.sql(
            f"GET @{target.ai}.ORIGINALS/{address} '{Path(tmp).as_uri()}/'"
        ).fetchall()
        files = list(Path(tmp).iterdir())
        if (
            not run.cur.sfqid
            or len(files) != 1
            or files[0].name != Path(address).name
            or files[0].is_symlink()
            or not files[0].is_file()
        ):
            raise ValueError("missing original")
        receipt.setdefault("originals", []).append(run.cur.sfqid)
        return files[0].read_bytes()


def _excerpt(block, annotation):
    before = block["text"][: annotation["index"]]
    quotes = re.findall(r'"([^"\r\n]{1,512})"', before)
    if not quotes or not quotes[-1].strip() or quotes[-1] not in annotation["text"]:
        raise ValueError("unbound quote")
    return quotes[-1]


def verify(run, engine, body, route, docs, expected, receipt):
    from ops.session import records

    m = engine.m
    scope = route["resource"]
    registry = m["capabilities"]
    bounds = registry["bounds"]
    expected_tool = route["agent"].lower().removesuffix("_agent") + "_" + scope
    hits = []
    support = {}
    for block in body["content"]:
        if block["type"] == "tool_result":
            tool = block["tool_result"]
            for item in tool["content"]:
                for hit in item.get("json", {}).get("search_results", []):
                    if (
                        tool["name"] != expected_tool
                        or hit["search_service_name"] != expected_tool
                        or hit["doc_id"] not in docs
                    ):
                        raise PermissionError("unauthorized search hit")
                    hits.append(hit)
        elif block["type"] == "text":
            for annotation in block.get("annotations", []):
                if annotation.get("type") == "cortex_search_citation":
                    key = annotation["doc_title"].rsplit(" | chunk=", 1)[-1]
                    quote = _excerpt(block, annotation)
                    if key in support and quote != support[key]:
                        raise ValueError("conflicting quotations")
                    support[key] = quote
    receipt["coverage_checked"] = True
    receipt["hits"] = [h["doc_title"].rsplit(" | chunk=", 1)[-1] for h in hits]
    if not hits and not support:
        return []
    if not 1 <= len(hits) <= bounds["top_k"] or not support:
        raise ValueError("unverified search results")
    rows = []
    for hit in hits:
        key = hit["doc_title"].rsplit(" | chunk=", 1)[-1]
        doc = docs[hit["doc_id"]]
        if (
            not re.fullmatch("[0-9a-f]{64}", key)
            or key in m.get("revoked", [])
            or key in support
            and expected
            and expected != doc["doc"]
        ):
            raise PermissionError("unavailable chunk")
        table = registry["services"][scope]["source"]
        origin = records(
            run.sql(
                f"""select doc_id,revision_id,content_hash,title,stage_path,scope_name,domain,
                chunk_id,chunk_index,chunk_text,location,page_number from {table}
                where chunk_id=%s and doc_id=%s and revision_id=%s and content_hash=%s
                and scope_name=%s limit 2""",
                params=(key, doc["doc"], doc["revision"], doc["content_hash"], scope),
            )
        )
        if len(origin) != 1 or not run.cur.sfqid:
            raise ValueError("ambiguous provenance")
        row = origin[0]
        receipt.setdefault("source_queries", []).append(run.cur.sfqid)
        title = " | ".join(
            [
                row["title"],
                "document=" + row["doc_id"],
                "revision=" + row["revision_id"],
                "location=" + row["location"],
                "sha256=" + row["content_hash"],
                "chunk=" + key,
            ]
        )
        if (
            row["stage_path"] != doc["address"]
            or row["domain"] != doc["domain"]
            or title != hit["doc_title"]
            or row["chunk_text"] != hit["text"]
        ):
            raise ValueError("stale search result")
        rows.append(dict(row, release_id=engine.t.release, status="APPROVED"))
    if len(canonical(support)) > bounds["max_evidence_bytes"]:
        raise ValueError("evidence packet too large")
    cache = {}

    def original(row):
        path = row["stage_path"]
        if path not in cache:
            cache[path] = _original(run, engine.t, path, receipt)
        return cache[path]

    keys = check(
        body,
        rows,
        original,
        release=engine.t.release,
        scopes={scope},
        revoked=set(m.get("revoked", [])),
        support=support.items(),
    )
    if set(keys) != support.keys():
        raise ValueError("unmatched citation")
    result = [
        dict(
            document=r["doc_id"],
            revision=r["revision_id"],
            chunk=r["chunk_id"],
            location=r["location"],
            page=r["page_number"],
            sha256=r["content_hash"],
            quotation=support[r["chunk_id"]],
        )
        for r in rows
        if r["chunk_id"] in keys
    ]
    receipt["citation_digest"] = digest(result)
    return result
