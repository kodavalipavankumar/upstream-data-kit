"""Document text for retrieval: PDF pages, HTML sections, text files and supporting workbooks."""
from __future__ import annotations

import datetime as dt
import os
import re

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from lxml import html as lxml_html

from .common import clean, file_sha256, norm_wellbore, short_hash
from .parsers_hfts import well_id
from .parsers_xlsx import open_wb

CHUNK_CHARS = 4000
MIN_TEXT_CHARS = 40

ATTRIBUTION = [
    {"source_dataset": "volve", "title": "Equinor Volve Data Village", "publisher": "Equinor ASA; data owners Equinor, ExxonMobil, Bayerngas and the Norwegian Petroleum Directorate", "landing_url": "https://www.equinor.com/energy/volve-data-sharing", "license_note": "The license.txt shipped with the data states CC BY-NC-SA 4.0, no resale, and attribution when shared. A separate Equinor terms PDF exists on the marketplace listing and was not downloaded. Confirm commercial demo use before external presentation.", "operational_context": "North Sea field data from Equinor's Volve development. Not a private operator operations.", "public_source_only": True},
    {"source_dataset": "fracfocus", "title": "FracFocus Chemical Disclosure Registry", "publisher": "FracFocus (Ground Water Protection Council and Interstate Oil and Gas Compact Commission)", "landing_url": "https://www.fracfocus.org/data-download", "license_note": "See https://www.fracfocus.org/terms. Source values are preserved; normalized values are in separate columns.", "operational_context": "Operator-submitted job-level chemical disclosures. Not pumping telemetry and not a private operator records. A listed supplier is not necessarily the fracturing contractor.", "public_source_only": True},
    {"source_dataset": "ut_gom2", "title": "UT-GOM2-2 Walker Ridge 313 rig operations", "publisher": "University of Texas at Austin UT-GOM2-2 project, via Zenodo", "landing_url": "https://zenodo.org/records/14680105", "license_note": "No dataset-specific license was exposed in the retrieved record. Verify terms before redistribution.", "operational_context": "Scientific methane-hydrate coring in the Gulf of Mexico from an offshore vessel. An operational analog only; not shale drilling and not a private operator operations.", "public_source_only": True},
    {"source_dataset": "hfts2", "title": "HFTS-2 curated field data", "publisher": "Colorado School of Mines deposit on Zenodo of data from the DOE/NETL HFTS-2 project", "landing_url": "https://zenodo.org/records/21340730", "license_note": "No dataset-specific license was exposed in the retrieved record. Verify terms before redistribution.", "operational_context": "Selected logs, surveys, fracture maps and DAS windows from Boxwood wells, Loving County, Texas. Not a complete pumping history and not a private operator operations.", "public_source_only": True},
    {"source_dataset": "nlog", "title": "NLOG borehole thematic data", "publisher": "TNO / Geological Survey of the Netherlands (NLOG)", "landing_url": "https://www.nlog.nl/en/boreholes", "license_note": "NLOG permits download, processing and editing with attribution: https://www.nlog.nl/en/disclaimer", "operational_context": "Dutch borehole surveys, stratigraphy and lab analyses. Includes non-petroleum wells. Not a private operator operations.", "public_source_only": True},
]


def dataset_of(rel):
    top = rel.replace("\\", "/").split("/")[0]
    return {"Volve": "volve", "FracFocusCSV": "fracfocus", "RigData": "ut_gom2", "HFTS2_FieldData": "hfts2", "NLOG": "nlog", "DailyOperations.pdf": "ut_gom2", "WellOperations.pdf": "ut_gom2"}.get(top)


def run_attribution(task, ctx):
    ctx.sink.add("DOCUMENTS.SOURCE_ATTRIBUTION", ATTRIBUTION)


def chunks(text):
    """Split on line boundaries so a chunk never exceeds CHUNK_CHARS."""
    out, cur, size = [], [], 0
    for line in text.split("\n"):
        while len(line) > CHUNK_CHARS:
            if cur:
                out.append("\n".join(cur))
                cur, size = [], 0
            out.append(line[:CHUNK_CHARS])
            line = line[CHUNK_CHARS:]
        if size + len(line) + 1 > CHUNK_CHARS and cur:
            out.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        out.append("\n".join(cur))
    return [c for c in out if c.strip()]


def _tidy(s):
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", s)).strip()


def _first_line(text):
    for line in text.split("\n"):
        t = line.strip()
        if len(t) >= 4:
            return t[:200]
    return None


def _pdf(ctx, rel):
    doc = pdfium.PdfDocument(ctx.src(rel))
    try:
        locations, need_ocr, issue = [], 0, None
        title = clean(doc.get_metadata_value("Title"))
        for i in range(len(doc)):
            page = doc[i]
            tp = page.get_textpage()
            text = _tidy(tp.get_text_range() or "")
            tp.close()
            prob = None
            if len(text) < MIN_TEXT_CHARS:
                has_image = any(True for _ in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=2))
                if has_image:
                    need_ocr += 1
                    prob = "needs_ocr: page has images and almost no extractable text"
                    ctx.issue("pdf_page_needs_ocr", rel, f"page {i + 1}", prob, severity="info")
            page.close()
            locations.append(("page", i + 1, f"page {i + 1}", text, prob))
        return locations, title, "pdf_metadata" if title else None, need_ocr, issue, "pypdfium2 text layer"
    finally:
        doc.close()


def _html(ctx, rel):
    with open(ctx.src(rel), "rb") as f:
        tree = lxml_html.fromstring(f.read())
    for bad in tree.xpath("//script|//style|//head"):
        bad.getparent().remove(bad)
    sections, current, name = [], [], "report header"
    title = None
    for el in tree.iter():
        if not isinstance(el.tag, str):
            continue
        klass = el.get("class") or ""
        if "DDR-SubReportHeader" in klass or el.tag in ("h1", "h2", "h3"):
            heading = _tidy(el.text_content())
            if heading:
                if current:
                    sections.append((name, current))
                name, current = heading[:100], []
                title = title or heading
                continue
        if el.text and el.text.strip():
            current.append(el.text.strip())
        if el.tail and el.tail.strip():
            current.append(el.tail.strip())
    if current:
        sections.append((name, current))
    seen, out = {}, []
    for label, parts in sections:
        seen[label] = seen.get(label, 0) + 1
        loc = f"section {label}" + (f" #{seen[label]}" if seen[label] > 1 else "")
        out.append(("section", None, loc, _tidy("\n".join(parts)), None))
    return out, title, "html_heading" if title else None, 0, None, "lxml.html text nodes"


def _text(ctx, rel):
    with open(ctx.src(rel), "rb") as f:
        raw = f.read()
    try:
        s = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        s = raw.decode("cp1252", errors="replace")
    s = _tidy(s)
    return [("lines", None, "whole file", s, None)], _first_line(s), "first_line", 0, None, "decoded text"


def _workbook(ctx, rel):
    wb = open_wb(ctx.src(rel))
    try:
        out = []
        for ws in wb.worksheets:
            rows = []
            for i, r in enumerate(ws.iter_rows(values_only=True), start=1):
                vals = [str(v) for v in r if v is not None]
                if vals:
                    rows.append(f"row {i}: " + " | ".join(vals))
                if i >= 5000:  # ponytail: supporting sheets only; raise if a large report sheet appears
                    ctx.issue("workbook_text_truncated", rel, ws.title, "Only the first 5000 rows were rendered to text.")
                    break
            out.append(("sheet", None, f"sheet {ws.title}", _tidy("\n".join(rows)), None))
        return out, os.path.basename(rel), "file_name", 0, None, "openpyxl cached values"
    finally:
        wb.close()


READERS = {"pdf": _pdf, "html": _html, "text": _text, "workbook": _workbook}


def _report_date(rel):
    name = os.path.basename(rel)
    m = re.search(r"_(\d{4})_(\d{2})_(\d{2})\.\w+$", name)
    try:
        if m:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        m = re.search(r"_(\d{2})(\d{2})(\d{4})(_draft)?\.\w+$", name)
        return dt.date(int(m[3]), int(m[1]), int(m[2])) if m else None
    except ValueError:
        return None


def _volve_links(rel):
    p = rel.replace("\\", "/")
    report = None
    if "Daily Drilling" in p:
        report = os.path.splitext(os.path.basename(p))[0]
    m = re.search(r"WellWellbore/[^/]+/(15_9-[^/]+)/", p)
    bore = norm_wellbore(m[1].replace("_", "/")) if m else None
    return report, bore


def run_documents(task, ctx):
    for rel in task["files"]:
        kind = task["params"]["kinds"][rel]
        try:
            locations, title, title_source, need_ocr, issue, method = READERS[kind](ctx, rel)
        except Exception as e:  # one bad document must not lose the batch; it stays visible as failed
            ctx.issue("document_unreadable", rel, "", f"{type(e).__name__}: {e}", severity="error")
            ctx.failed.append(rel)
            ctx.sink.add("DOCUMENTS.DOCUMENT", [{"doc_id": short_hash(rel), "source_dataset": dataset_of(rel), "rel_path": rel, "file_name": os.path.basename(rel), "doc_type": kind, "extraction_status": "failed", "extraction_issue": f"{type(e).__name__}: {e}"[:500]}])
            continue
        doc_id, dataset = short_hash(rel), dataset_of(rel)
        report, bore = _volve_links(rel) if dataset == "volve" else (None, None)
        preferred = not (kind == "html" and report)
        if not title:  # a form field such as "Wind: n/a" is not a title, so prefer the file name then
            first = next((_first_line(t) for _, _, _, t, _ in locations if t), None)
            looks_like_title = first and ":" not in first and len(first) <= 100
            title, title_source = (first, "first_line") if looks_like_title else (os.path.basename(rel), "file_name")
        rows, with_text = [], 0
        for typ, page, loc, text, prob in locations:
            parts = chunks(text) if text else []
            with_text += bool(parts)
            for ci, part in enumerate(parts):
                rows.append({"doc_id": doc_id, "source_dataset": dataset, "rel_path": rel, "location_type": typ, "page_number": page, "location": loc, "chunk_index": ci, "chunk_text": part, "n_chars": len(part), "extraction_method": method, "extraction_issue": prob, "preferred_for_retrieval": preferred})
        ctx.sink.add("DOCUMENTS.DOCUMENT_TEXT", rows)
        n = len(locations)
        status = "empty" if with_text == 0 and not need_ocr else "needs_ocr" if with_text == 0 else "partial" if need_ocr else "ok"
        twin = None
        if report and kind == "html":
            twin = rel.replace("Daily Drilling Report - HTML Version", "Daily Drilling report - PDF Version")[:-5] + ".pdf"
        elif report and kind == "pdf":
            twin = rel.replace("Daily Drilling report - PDF Version", "Daily Drilling Report - HTML Version")[:-4] + ".html"
        hole = re.search(r"(H00\d)", os.path.basename(rel))
        ctx.sink.add("DOCUMENTS.DOCUMENT", [{"doc_id": doc_id, "source_dataset": dataset, "rel_path": rel, "file_name": os.path.basename(rel), "doc_type": kind, "title": title, "title_source": title_source, "report_date": _report_date(rel), "n_locations": n, "n_locations_with_text": with_text, "n_locations_need_ocr": need_ocr, "extraction_status": status, "extraction_issue": issue, "preferred_for_retrieval": preferred, "twin_rel_path": twin, "ddr_report_id": report, "wellbore_norm": bore, "hfts_well_id": well_id(rel) if dataset == "hfts2" else None, "rig_hole": hole[1] if hole and dataset == "ut_gom2" else None, "sha256": file_sha256(ctx.src(rel))}])
