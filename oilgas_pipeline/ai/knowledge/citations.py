"""Validate observed Search annotations against independently authorized original bytes."""

from hashlib import sha256
import re
from ai.release.snapshot import digest


def check(answer, rows, original, *, release, scopes, revoked, support):
    """rows are current, reviewed hits. support contains independently reviewed (chunk, quote) pairs."""
    if (
        answer.get("status") != "completed"
        or answer.get("error")
        or answer.get("warnings")
    ):
        raise ValueError("incomplete response")
    index = {}
    for row in rows:
        key = row["chunk_id"]
        if key in index:
            raise ValueError("duplicate chunk")
        index[key] = row
    hits = {}
    used = []
    for block in answer["content"]:
        result = block.get("tool_result")
        if result:
            if result["status"] != "success":
                raise ValueError("failed retrieval")
            for item in result["content"]:
                for hit in item.get("json", {}).get("search_results", []):
                    if not hit["id"] or hit["id"] in hits:
                        raise ValueError("duplicate hit")
                    hits[hit["id"]] = hit
        if block["type"] != "text":
            continue
        seen = set()
        for a in block.get("annotations", []):
            if a.get("type") != "cortex_search_citation":
                continue
            hit = hits.get(a["search_result_id"])
            pos = a["index"]
            if (
                not hit
                or type(pos) is not int
                or not 0 <= pos <= len(block["text"])
                or (pos, hit["id"]) in seen
                or any(hit[k] != a[k] for k in ("doc_id", "doc_title", "text"))
            ):
                raise ValueError("unmatched annotation")
            seen.add((pos, hit["id"]))
            parts = a["doc_title"].rsplit(" | ", 5)
            if len(parts) != 6 or not parts[-1].startswith("chunk="):
                raise ValueError("missing labeled citation")
            key = parts[-1][6:]
            if key not in index:
                raise ValueError("unknown chunk")
            row = index[key]
            doc, rev, loc, h = (
                row[k] for k in ("doc_id", "revision_id", "location", "content_hash")
            )
            if (
                row["release_id"] != release
                or row["scope_name"] not in scopes
                or row["status"] != "APPROVED"
                or {doc, rev, h, key} & revoked
            ):
                raise PermissionError("citation unavailable")
            if (
                not doc
                or not rev
                or not loc
                or a["doc_id"] != doc
                or parts
                != [
                    row["title"],
                    "document=" + doc,
                    "revision=" + rev,
                    "location=" + loc,
                    "sha256=" + h,
                    "chunk=" + key,
                ]
                or a["text"] != row["chunk_text"]
                or not a["text"].strip()
            ):
                raise ValueError("citation identity")
            raw = original(row)
            if sha256(raw).hexdigest() != h:
                raise ValueError("original changed")
            text = row["chunk_text"]
            expected = sha256(
                "|".join((rev, loc, str(row["chunk_index"]), text)).encode()
            ).hexdigest()
            if (
                row["scope_name"] == "knowledge"
                and row["chunk_index"] == 0
                and loc == "paragraph 1"
                and raw == text.encode()
            ):
                expected = digest([doc, text])
            if "parser" in row and "offset" in row:
                from ai.knowledge.catalog import Chunk

                expected = Chunk(
                    rev,
                    loc,
                    row["offset"],
                    text,
                    row["parser"],
                    row.get("well", ""),
                    row.get("report", ""),
                    row.get("day", ""),
                ).id
            if expected != key:
                raise ValueError("chunk changed")
            if raw.startswith(b"%PDF-"):
                import pypdfium2 as pdf

                with pdf.PdfDocument(raw) as stream:
                    page = row["page_number"]
                    if (
                        type(page) is not int
                        or not 1 <= page <= len(stream)
                        or loc != f"page {page}"
                    ):
                        raise ValueError("page")
                    source = stream[page - 1].get_textpage().get_text_bounded()
            else:
                try:
                    source = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    source = raw.decode("cp1252")
                line_range = re.fullmatch(
                    r"normalized lines ([1-9]\d*)-([1-9]\d*)", loc
                )
                if line_range:
                    from oilgas.parsers_docs import chunks, _tidy

                    normalized = _tidy(source)
                    parts = chunks(normalized)
                    idx = row["chunk_index"]
                    if (
                        type(idx) is not int
                        or not 0 <= idx < len(parts)
                        or "\n".join(parts) != normalized
                    ):
                        raise ValueError("text cannot be located")
                    start = 1 + sum(c.count("\n") + 1 for c in parts[:idx])
                    if (start, start + parts[idx].count("\n")) != tuple(
                        map(int, line_range.groups())
                    ) or text != parts[idx]:
                        raise ValueError("line span")
                    source = parts[idx]
                elif loc == "whole file":
                    raise ValueError("unlocated document")
                match = re.fullmatch(r"paragraph ([1-9]\d*)", loc)
                if match:
                    paragraphs = re.split(r"\r?\n\s*\r?\n", source)
                    if int(match[1]) > len(paragraphs):
                        raise ValueError("paragraph")
                    source = paragraphs[int(match[1]) - 1]
            if not any(
                ch == key and quote.strip() and quote in text and quote in source
                for ch, quote in support
            ):
                raise ValueError("unverified supporting span")
            used.append(key)
    if not used:
        raise ValueError("no grounded citation")
    return list(dict.fromkeys(used))
