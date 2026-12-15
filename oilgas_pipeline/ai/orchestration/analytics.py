"""Direct Analyst context. The client returns a proposed statement for independent review only."""

from math import isfinite

from ai.release.snapshot import canonical
from ai.ci.semantic import views


def request(
    client,
    question,
    grants,
    *,
    logical=None,
    resolver=None,
    phrases=(),
    domain="",
    as_of=None,
):
    if "structured" not in grants:
        raise PermissionError("structured permission")
    if phrases:
        if not resolver or resolver.target != client.target or not as_of:
            raise ValueError("missing approved context")
        packet = resolver.packet(phrases, domain, grants, as_of)
        names = {x["view"] for x in packet["bindings"]}
        if len(names) != 1:
            raise ValueError("multiple grains")
        view = names.pop()
        if logical and view != views(client.target)[logical]["name"]:
            raise ValueError("wrong view")
        question += (
            "\nUse these approved fields, grain and units. "
            + canonical(packet).decode()
        )
    elif logical:
        view = views(client.target)[logical]["name"]
    else:
        raise ValueError("clarify metric")
    return client.analyst(view, question)


def peers(subject, rows):
    """Compare only pre-reviewed cohort members. Never infer a treatment from multiple filings."""
    required = ("cohort", "window", "unit", "definition", "coverage")
    if not all(subject.get(k) for k in required) or subject["coverage"] != "complete":
        return None

    def valid_value(row):
        v = row.get("value")
        return type(v) in (int, float) and isfinite(v) and v >= 0

    if not subject.get("well") or not valid_value(subject):
        return None
    eligible = {}
    for row in rows:
        if (
            not row.get("well")
            or row["well"] == subject["well"]
            or any(row.get(k) != subject[k] for k in required)
        ):
            continue
        if row.get("status") != "MATCHED" or not valid_value(row):
            continue
        if row["well"] in eligible:
            return None
        eligible[row["well"]] = row["value"]
    if (
        len(eligible) < 2
        or subject.get("status") != "MATCHED"
        or subject.get("value") is None
    ):
        return None
    return {
        "peers": len(eligible),
        "below": sum(v < subject["value"] for v in eligible.values()),
        "unit": subject["unit"],
        "limitations": "Descriptive rank only. No causal conclusion.",
    }
