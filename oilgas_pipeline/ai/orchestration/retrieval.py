"""Verify scoped native Search citations against approved rows and original bytes."""

from pathlib import Path
import json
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
        if not row["doc"] or row["doc"] in valid:
            raise PermissionError("ambiguous document revision")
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
    """Resolve a quote or adjacent statement to an exact, original span."""
    text = block["text"]
    index = annotation["index"]
    if type(index) is not int or not 0 <= index <= len(text):
        raise ValueError("annotation offset")
    before = text[:index]
    quotes = list(re.finditer(r'["“]([^"“”]{1,512})["”]', before))
    if quotes:
        quote = quotes[-1]
        if not re.fullmatch(r"[\s.,;:()\[\]*\d-]*", before[quote.end() :]):
            raise ValueError("nonadjacent quotation")
        candidate = quote[1]
    else:
        candidate = re.sub(r"\s*\[\d+\]\s*$", "", before).rsplit("\n", 1)[-1]
    words = candidate.split()
    if not words or len(candidate) > 512:
        raise ValueError("missing supporting text")
    match = re.search(r"\s+".join(map(re.escape, words)), annotation["text"])
    if not match:
        raise ValueError("unbound quote")
    return match[0]


def _relevant(phrase, content):
    stop = {
        "and",
        "for",
        "the",
        "any",
        "which",
        "with",
        "from",
        "that",
        "what",
        "report",
        "about",
        "document",
        "find",
        "show",
        "page",
        "of",
        "or",
        "is",
        "to",
        "in",
        "at",
        "by",
        "are",
        "on",
    }

    def words(text):
        return {
            w
            for w in re.findall(r"\w+", text.casefold())
            if len(w) > 1 and w not in stop
        }

    tokens = words(phrase)
    return bool(tokens & words(content))


def filters(task, expected):
    constraints = {c["field"].upper(): c["value"] for c in task.get("filters", [])}
    if expected and constraints.setdefault("DOC_ID", expected) != expected:
        raise PermissionError("conflicting document scope")
    return constraints


def _criteria(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not value:
        return {}
    if not isinstance(value, dict):
        raise ValueError("search predicate")
    terms = value["@and"] if set(value) == {"@and"} else [value]
    out = {}
    for clause in terms:
        if set(clause) != {"@eq"}:
            raise PermissionError("search predicate")
        ((field, val),) = clause["@eq"].items()
        if field.upper() in out:
            raise ValueError("repeated attribute")
        out[field.upper()] = val
    return out


def verify(
    run, engine, body, route, docs, expected, receipt, *, phrase=None, task=None
):
    from ops.session import records

    m = engine.m
    scope = route["resource"]
    registry = m["capabilities"]
    bounds = registry["bounds"]
    expected_tool = route["agent"].lower().removesuffix("_agent") + "_" + scope
    hits = []
    support = {}
    searches = []
    observed = []
    criteria = filters(task or receipt.get("resolved_task", {}), expected)
    if set(criteria) - set(registry["services"][scope]["attributes"]) or any(
        not re.fullmatch("[A-Z][A-Z0-9_]*", k) for k in criteria
    ):
        raise PermissionError("unknown search attribute")
    for block in body["content"]:
        if block["type"] == "tool_use" and block["tool_use"]["name"] == expected_tool:
            params = block["tool_use"]["input"]
            searches.append(params)
        elif block["type"] == "tool_result":
            tool = block["tool_result"]
            for item in tool["content"]:
                if tool["name"] == expected_tool and "search_results" in item.get(
                    "json", {}
                ):
                    value = item["json"]["search_results"]
                    if tool["status"] != "success" or not isinstance(value, list):
                        raise ValueError("unverified native retrieval")
                    observed.append(tool["tool_use_id"])
                for hit in item.get("json", {}).get("search_results", []):
                    if (
                        tool["name"] != expected_tool
                        or hit["search_service_name"] != expected_tool
                        or hit["doc_id"] not in docs
                        or expected
                        and hit["doc_id"] != expected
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
    if phrase:
        (params,) = searches
        request = params.get("query", params.get("search_query", ""))
        if not isinstance(request, str) or not _relevant(phrase, request):
            raise ValueError("unrelated search")
        if len(observed) != 1 or not observed[0]:
            raise ValueError("missing native search result")
        if _criteria(params.get("filter")) != criteria:
            raise PermissionError("native search filter mismatch")
        receipt["search"] = dict(
            input=digest(params),
            phrase=digest(phrase),
            document=expected,
            criteria=digest(criteria),
            service=registry["services"][scope]["name"],
        )
        receipt["search_trace"] = {
            k: v
            for k, v in body.items()
            if k in ("status", "error", "error_code", "warnings", "request_id")
        }
        receipt["search_trace"]["content"] = [
            b
            for b in body["content"]
            if b["type"] in ("tool_use", "tool_result")
            or b["type"] == "text"
            and b.get("annotations")
        ]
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
            or expected
            and expected != doc["doc"]
        ):
            raise PermissionError("unavailable chunk")
        table = registry["services"][scope]["source"]
        extra = "".join(
            ", " + k
            for k in sorted(criteria.keys() - {"DOC_ID", "REVISION_ID", "DOMAIN"})
        )
        origin = records(
            run.sql(
                f"""select doc_id,revision_id,content_hash,title,stage_path,scope_name,domain,
                chunk_id,chunk_index,chunk_text,location,page_number{extra} from {table}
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
            or doc.get("title") is not None
            and row["title"] != doc["title"]
            or title != hit["doc_title"]
            or row["chunk_text"] != hit["text"]
            or row["chunk_id"] != key
            or row["doc_id"] != doc["doc"]
            or row["revision_id"] != doc["revision"]
            or row["content_hash"] != doc["content_hash"]
            or row["scope_name"] != scope
            or any(str(row[k.lower()]) != val for k, val in criteria.items())
        ):
            raise ValueError("stale search result")
        if (
            phrase
            and key in support
            and not _relevant(phrase, support[key] + " " + row["title"])
        ):
            raise ValueError("irrelevant citation")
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
