"""Admit only declared identifier, numerator, denominator and context edges."""

from ai.release.snapshot import digest


class Ambiguity(ValueError):
    """A live parent selected multiple candidate identifiers."""


class Missing(ValueError):
    """A verified parent did not supply the requested identifier."""


def parents(task):
    return list(
        dict.fromkeys(
            ([task["parent"]] if task["parent"] else [])
            + [p["task"] for p in task.get("parents", [])]
        )
    )


def _output(task, route, registry):
    name = route["resource"]
    if route["kind"] == "tool":
        return registry["tools"][name]["columns"]
    if route["kind"] == "citation":
        return {"document": "text", "quotation": "passage"}
    if route["kind"] == "measurement":
        view = registry["views"][name]
        return {
            **{
                g["field"]: view["dimensions"][g["field"]]["type"]
                for g in task["groups"]
                if g["grain"] == "raw"
            },
            **{
                g["field"]: view["metrics"][g["field"]]["type"]
                for g in task["measures"]
            },
        }
    return {}


def validate(task, route, prior, routes, registry):
    resource = route["resource"]
    targets = {}
    if task.get("parents") and task["parent"]:
        raise ValueError("mixed dependency syntax")
    for edge in task.get("parents", []):
        parent = edge["task"]
        field = edge["field"]
        argument = edge["argument"]
        if parent not in prior or argument in targets or not argument:
            raise ValueError("unknown or repeated dependency")
        origin = prior[parent]
        source = routes[origin["route"]]
        visible = _output(origin, source, registry)
        if field not in visible:
            raise ValueError("undeclared source field")
        kind = route["kind"]
        if kind == "measurement":
            view = registry["views"][resource]
            if argument == "context":
                if not task["terms"] or not (
                    source["resource"] == "knowledge"
                    and field == "quotation"
                    or source["resource"] == "resolve_approved_term"
                    and field == "term_id"
                ):
                    raise ValueError("missing authority")
            elif (
                argument not in view["dimensions"]
                or visible[field] != view["dimensions"][argument]["type"]
                or any(f["field"] == argument for f in task["filters"])
                or not (
                    (
                        field == argument
                        and field
                        in {
                            "well_key",
                            "disclosure_id",
                            "report_id",
                            "pdf_doc_id",
                            "api_10",
                        }
                    )
                    or field in {"document", "doc_id"}
                    and argument == view["documents"].get("operations")
                )
                or source["kind"] == "citation"
                and source["resource"] != "operations"
            ):
                raise ValueError("unapproved identifier edge")
        elif kind == "tool":
            tool = registry["tools"][resource]
            if field not in tool["dependencies"].get(argument, []) or (
                tool["kind"] != "knowledge"
                and (visible[field] == "number") != (tool["args"][argument] == "number")
            ):
                raise ValueError("tool dependency")
            if tool["kind"] == "knowledge" and (
                source["kind"] != "tool"
                or registry["tools"][source["resource"]]["kind"] != "bridge"
            ):
                raise ValueError("knowledge requires an observed bridge")
            if source["kind"] == "citation" and source["resource"] != tool["scope"]:
                raise PermissionError("foreign document")
        elif kind == "citation":
            if (
                resource != "operations"
                or argument != "document"
                or field not in {"pdf_doc_id", "doc_id"}
            ):
                raise ValueError("unapproved evidence edge")
        else:
            raise ValueError("external data transfer")
        targets[argument] = edge
    if route["kind"] == "tool":
        tool = registry["tools"][resource]
        if set(tool.get("required_edges", [])) - targets.keys():
            raise ValueError("missing required parent")
        if (
            tool["kind"] == "water_cut"
            and targets["oil"]["task"] != targets["water"]["task"]
        ):
            raise ValueError("incompatible populations")
    return targets


def bind(task, route, registry, evidence, terms, receipt):
    """Resolve each field from one verified record. Never choose a candidate by position."""
    task = dict(
        task, filters=list(task["filters"]), arguments=list(task.get("arguments", []))
    )
    context = None
    document = None
    proofs = []
    anchors = {}
    # A unique parent key can narrow another parent's rows, but only for an
    # approved identity operator. Other fields never authorize an ad-hoc join.
    for edge in task.get("parents", []):
        field = edge["field"]
        if field not in {"well_key", "disclosure_id", "report_id", "pdf_doc_id"}:
            continue
        data = evidence[edge["task"]]
        if data["status"] != "OK" or len(data["rows"]) != 1:
            continue
        value = data["rows"][0][data["columns"].index(field)]
        if value and anchors.setdefault(field, value) != value:
            raise Ambiguity("conflicting identities")
    for edge in task.get("parents", []):
        parent = edge["task"]
        field = edge["field"]
        key = edge["argument"]
        data = evidence[parent]
        narrowing = {}
        if data["status"] != "OK":
            raise Missing("missing dependency")
        if (
            key == "metric"
            and route["kind"] == "tool"
            and registry["tools"][route["resource"]]["kind"] == "knowledge"
        ):
            if not any(
                row[data["columns"].index(field)] is not None for row in data["rows"]
            ):
                raise Missing("unverified metric")
            tool = registry["tools"][route["resource"]]
            value = tool["aliases"].get(field, field)
            approved = next(
                x["value"] for x in task["arguments"] if x["name"] == "approved_term"
            )
            if approved not in terms or terms[approved]["field"] != value:
                raise PermissionError("unapproved field binding")
        elif field == "quotation" and key == "context":
            if not data["citations"]:
                raise Missing("unverified source")
            context = data
            value = digest(data["citations"])
        elif field == "document":
            ids = {c["document"] for c in data["citations"]}
            if len(ids) != 1:
                raise Ambiguity("specify one document")
            value = ids.pop()
        else:
            rows = data["rows"]
            if field in {"well_key", "disclosure_id", "report_id", "pdf_doc_id"}:
                for identity, expected in anchors.items():
                    if identity == field or identity not in data["columns"]:
                        continue
                    i = data["columns"].index(identity)
                    narrowed = [row for row in rows if row[i] == expected]
                    narrowing[identity] = dict(
                        key=digest(expected), before=len(rows), after=len(narrowed)
                    )
                    rows = narrowed
            if not rows:
                raise Missing("no matching record")
            if len(rows) != 1:
                raise Ambiguity("select one record")
            i = data["columns"].index(field)
            value = rows[0][i]
            if value is None or value == "":
                raise Missing("missing value")
            if key == "context":
                if value not in task["terms"] or value not in terms:
                    raise PermissionError("wrong definition")
            if (
                key == "amount"
                and data["units"][i]
                != dict((p["name"], p["value"]) for p in task["arguments"])["from_unit"]
            ):
                raise ValueError("conversion source mismatch")
        proofs.append(
            dict(edge, parent_digest=digest(data), value_digest=digest(value))
        )
        if narrowing:
            proofs[-1]["narrowing"] = narrowing
        if key == "context":
            continue
        if route["kind"] == "measurement":
            task["filters"].append(dict(field=key, op="=", value=str(value)))
        elif route["kind"] == "citation":
            document = value
        else:
            task["arguments"].append(dict(name=key, value=str(value)))
    if proofs:
        receipt["bindings"] = proofs
    return task, document, context
