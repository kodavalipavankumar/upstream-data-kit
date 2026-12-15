"""Append a reviewed correction before sealing, preserving the previous attempt."""

from ai.release.snapshot import digest
from ops.corpus import corpus

PLANE = "OILGAS_OPS.CONTROL_PLANE."


def append_review(r, t, prior, review, approved):
    if (
        r.role != "OILGAS_RELEASE_OWNER"
        or t.env != "PROD"
        or t.release == "R0001"
        or digest(review) != approved
        or review["release"] != t.release
        or review["environment"] != "PROD"
        or prior["source"] != review["source"]
        or prior["release"] != t.release
    ):
        raise PermissionError("review scope")
    entries = corpus(review["source"])
    (new,) = set(review["decisions"]) - set(prior["decisions"])
    old = [x for x in entries if x["doc"] != new]
    if digest(entries) != review["corpus"] or digest(old) != prior["corpus"]:
        raise ValueError("not an additive correction")
    (row,) = [x for x in entries if x["doc"] == new and x["scope"] == "operations"]
    decision = review["decisions"][new]
    if decision["status"] != "APPROVED" or not all(
        decision[k].strip()
        for k in ("title", "publisher", "license", "effective", "reviewer", "reason")
    ):
        raise PermissionError("missing review")
    table = t.db + ".KNOWLEDGE.APPROVED_REVISIONS"

    def verify(items):
        rows = r.sql(
            "select doc_id,revision_id,content_hash,stage_path,scope_name,domain from "
            + table
            + " where release_id=%s and status='APPROVED'",
            params=(t.release,),
        ).fetchall()
        if sorted(rows) != sorted(
            tuple(
                x[k]
                for k in (
                    "doc",
                    "revision",
                    "content_hash",
                    "address",
                    "scope",
                    "domain",
                )
            )
            for x in items
        ):
            raise ValueError("membership drift")

    r.sql("begin")
    try:
        for name in (
            "SEALED_RELEASE_MANIFEST",
            "ACTIVE_RELEASE",
            "VALIDATION_ATTESTATION",
        ):
            if r.sql(
                f"select count(*) from {PLANE}{name} where release_id=%s",
                params=(t.release,),
            ).fetchone()[0]:
                raise PermissionError("immutable or serving release")
        verify(old)
        r.sql(
            f"insert into {table} select %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'APPROVED',to_date(%s),%s",
            params=(
                new,
                row["revision"],
                row["content_hash"],
                row["address"],
                row["scope"],
                row["domain"],
                decision["title"],
                decision["publisher"],
                decision["license"],
                t.release,
                decision["effective"],
                decision["reviewer"],
            ),
        )
        inserted = r.cur.sfqid
        verify(entries)
        r.sql("commit")
        return inserted
    except BaseException:
        r.sql("rollback")
        raise


def update_sources(run, t, compiled, doc):
    """Materialize only the new document through the exact compiled dbt projections."""
    if run.role != "OILGAS_PROD_DEPLOY" or t.env != "PROD" or t.release == "R0001":
        raise PermissionError("unsealed candidate builder")
    proof = {}
    run.sql("begin")
    try:
        for table in (
            "approved_document_revisions",
            "original_evidence",
            "operations_doc_source",
        ):
            query = (compiled / (table + ".sql")).read_text(encoding="utf8")
            if (
                ";" in query
                or t.schema("KNOWLEDGE") not in query
                and t.db + ".KNOWLEDGE." not in query
            ):
                raise ValueError("unbound source")
            query = query.replace("%", "%%")
            physical = t.schema("KNOWLEDGE") + "." + table
            run.sql(
                "insert into "
                + physical
                + " select x.* from ("
                + query
                + ") x where x.doc_id=%s and not exists (select 1 from "
                + physical
                + " where doc_id=%s)",
                params=(doc, doc),
            )
            proof[table] = run.cur.sfqid
            for left, right in (
                (physical, "(" + query + ")"),
                ("(" + query + ")", physical),
            ):
                if run.sql(
                    "select * from "
                    + left
                    + " where doc_id=%s minus select * from "
                    + right
                    + " where doc_id=%s",
                    params=(doc, doc),
                ).fetchall():
                    raise ValueError("compiled result mismatch")
        rows = run.sql(
            "select chunk_id,page_number,report_date,well_key,content_hash from "
            + physical
            + " where doc_id=%s and chunk_text ilike '%%FREED STUCK PIPE%%'",
            params=(doc,),
        ).fetchall()
        if len(rows) != 1 or rows[0][1] != 1 or str(rows[0][2]) != "1998-01-11":
            raise ValueError("citation mismatch")
        proof["evidence"] = rows
        run.sql("commit")
        return proof
    except BaseException:
        run.sql("rollback")
        raise
