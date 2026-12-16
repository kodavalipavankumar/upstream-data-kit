"""Corroborate Analyst SQL against a typed plan and an independent physical query.

Only the parameterized physical statement is submitted by this application.
The semantic statements are comparison grammars for native Analyst output.
"""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from datetime import date, datetime

from ai.orchestration.attestation import prove
from ai.orchestration.intent import MAX_ROWS, typed, constraints
from ai.release.snapshot import digest


@dataclass(frozen=True)
class Query:
    columns: tuple
    types: tuple
    units: tuple
    semantic: tuple
    reference: str
    params: tuple
    dimension_count: int

    def attest(self, statement):
        if (
            not isinstance(statement, str)
            or not statement.strip()
            or len(statement) > 30000
        ):
            raise ValueError("missing statement")
        return [label.upper() for label in prove(statement, self)]


def _group(g, d, physical):
    x = d["expression"] if physical else d["ref"]
    if g["grain"] == "bin":
        width = typed(g["width"], d)
        x = f"floor({x}/{width})*{width}"
    elif g["grain"] != "raw":
        x = f"date_trunc('{g['grain']}',{x})"
    if physical or g["grain"] != "raw":
        x += " as " + g["field"]
    return x


def _literal(value):
    if isinstance(value, (date, datetime)):
        return (
            ("timestamp_ntz" if isinstance(value, datetime) else "date")
            + " '"
            + str(value)
            + "'"
        )
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return str(value)


def compile_query(task, v):
    """Compile a verified intent. Every identifier must be resolved in the signed resource."""
    dims, metrics = v["dimensions"], v["metrics"]
    groups = [g["field"] for g in task["groups"]]
    measures = [m["field"] for m in task["measures"]]
    columns = groups + measures
    fields = [dims[k] for k in groups] + [metrics[k] for k in measures]
    distinct = metrics[measures[0]].get("distinct_sum")
    filters = list(task["filters"])
    if distinct:
        filters.extend(f for f in distinct["filters"] if f not in filters)
    constraints(filters, dims)
    where = []
    physical = []
    args = []
    for key in sorted(task["named"]):
        where.append(v["filters"][key]["ref"])
        physical.append(v["filters"][key]["expression"])
    for f in filters:
        d = dims[f["field"]]
        op = f["op"]
        a = d["ref"] + " " + op
        b = d["expression"] + " " + op
        if not op.startswith("is "):
            val = typed(f["value"], d)
            args.append(val)
            a += " " + _literal(val)
            b += " %s"
        physical.append(b)
        where.append(a)
    order = []
    if task["order"]:
        order.append(task["order"] + " " + task["direction"] + " nulls last")
        order.extend(k + " asc nulls last" for k in groups if k != task["order"])
    suffix = " order by " + ", ".join(order) if order else ""
    if groups:
        suffix += " limit " + str(task["top"] or MAX_ROWS + 1)
    md = " metrics " + ", ".join(metrics[k]["ref"] for k in measures)
    gd = (
        " dimensions "
        + ", ".join(_group(g, dims[g["field"]], False) for g in task["groups"])
        if groups
        else ""
    )
    cond = " where " + " and ".join(where) if where else ""
    semantic = tuple(
        f"select {projection} from semantic_view({v['name']}{clause}{cond})" + suffix
        for projection in ("*", ", ".join(columns))
        for clause in dict.fromkeys([gd + md, md + gd])
    )
    # Assemble from the sealed physical columns and expressions. Enforce only FK-to-PK joins.
    root = v["root"]
    projection = [_group(g, dims[g["field"]], True) for g in task["groups"]]
    projection += [metrics[k]["expression"] + " as " + k for k in measures]
    source = " from " + v["tables"][root]["name"] + " " + root
    for alias, j in sorted(v["joins"].items()):
        on = " and ".join(
            f"{root}.{left}={alias}.{right}"
            for left, right in zip(j["local"], j["foreign"], strict=True)
        )
        source += f" left join {v['tables'][alias]['name']} {alias} on {on}"
    if distinct:
        keys = distinct["key"]
        fact = v["facts"][distinct["fact"]]
        projection = [*groups, f"sum({distinct['fact']}) as {measures[0]}"]
        inner = [dims[k]["expression"] + " as " + k for k in keys] + [
            fact["expression"] + " as " + distinct["fact"]
        ]
        semantic_inner = ", ".join([*keys, distinct["fact"]])
        logical = ", ".join(dims[k]["ref"] for k in keys)
        clause = f" dimensions {logical} facts {fact['ref']}"
        outer = "select " + ", ".join(projection) + " from (select distinct "
        group_by = (
            " group by " + ", ".join(str(i + 1) for i in range(len(groups)))
            if groups
            else ""
        )
        semantic = (
            outer
            + semantic_inner
            + f" from semantic_view({v['name']}{clause}{cond}))"
            + group_by
            + suffix,
        )
        source = " from (select distinct " + ", ".join(inner) + source
    sql = "select " + ", ".join(projection) + source
    if args:
        sql = sql.replace("%", "%%")
    if physical:
        sql += " where " + " and ".join(physical)
    if distinct:
        sql += ")"
    if groups:
        sql += " group by " + ", ".join(str(i + 1) for i in range(len(groups)))
    return Query(
        tuple(columns),
        tuple(f["type"] for f in fields),
        tuple(f.get("unit", f["type"]) for f in fields),
        semantic,
        sql + suffix,
        tuple(args),
        len(groups),
    )


def compare(query, shown, physical, ordered):
    """Match cells with type-aware NULL and decimal handling, rejecting partial/truncated results."""
    if len(shown) != len(physical) or len(shown) > MAX_ROWS:
        raise ValueError("row count")

    def convert(row):
        if len(row) != len(query.columns):
            raise ValueError("result shape")
        return tuple(
            None if v is None else typed(v, {"type": kind})
            for v, kind in zip(row, query.types, strict=True)
        )

    expected = [convert(row) for row in physical]
    actual = [convert(row) for row in shown]

    def identity(row):
        return row[: query.dimension_count]

    lookup = {identity(row): row for row in expected}
    if len(lookup) != len(expected) or len(set(map(identity, actual))) != len(actual):
        raise ValueError("duplicate result grain")
    if ordered and list(lookup) != list(map(identity, actual)):
        raise ValueError("result order")
    for row in actual:
        if identity(row) not in lookup:
            raise ValueError("missing requested group")
        for observed, reference in zip(row, lookup[identity(row)], strict=True):
            if observed == reference:
                continue
            if not isinstance(observed, Decimal) or not isinstance(reference, Decimal):
                raise ValueError("null or value mismatch")
            with localcontext() as ctx:
                ctx.prec = 48
                if reference == reference.to_integral_value() or abs(
                    observed - reference
                ) > Decimal("1e-7"):
                    raise ValueError("numeric drift")
    return actual


def _display(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def corroborate(run, task, v, query, statement, receipt):
    if (
        statement["fields"]
        != statement.get("attested_aliases", [x.upper() for x in query.columns])
        or statement["view"] != v["name"]
    ):
        raise ValueError("projection drift")
    ref = run.sql(query.reference, params=query.params or None)
    actual = ref.fetchmany(MAX_ROWS + 1)
    if (
        not ref.sfqid
        or ref.sfqid
        in (
            statement["query"],
            statement["history"],
            statement["result_scan"],
            receipt["query"],
        )
        or [d[0].upper() for d in ref.description] != [x.upper() for x in query.columns]
    ):
        raise ValueError("unverified reference")
    receipt.update(
        reference=ref.sfqid,
        physical=digest(actual),
        parameter_digest=digest(query.params),
        reference_sql=digest(query.reference),
    )
    rows = compare(query, statement["rows"], actual, bool(task["order"]))
    units = list(query.units)
    cols = list(query.columns)
    count = query.dimension_count
    status = (
        "OK"
        if rows and any(x is not None for row in rows for x in row[count:])
        else "NO_DATA"
    )
    if task["operation"] == "rate":
        units.append(units[-2] + "/" + units[-1])
        cols.append("rate")
        receipt["derivations"] = [
            dict(
                operation="rate",
                field="rate",
                unit=units[-1],
                numerator=cols[-3],
                denominator=cols[-2],
                precision=38,
                source_rows=digest([[_display(x) for x in row] for row in rows]),
            )
        ]
        with localcontext() as ctx:
            ctx.prec = 38
            rows = [
                (*row, None if row[-2] is None or not row[-1] else row[-2] / row[-1])
                for row in rows
            ]
        if not any(row[-1] is not None for row in rows):
            status = "NO_DATA"
    if task["operation"] in ("compare", "trend") and len(rows) < 2:
        status = "NO_DATA"
    if status == "OK" and any(x is None for row in rows for x in row[count:]):
        status = "PARTIAL"
    return dict(
        view=v["name"].split(".")[-1],
        columns=cols,
        units=units,
        rows=[[_display(x) for x in row] for row in rows],
        status=status,
        citations=[],
        grain=v["grain"],
        coverage=v["policy"],
    )
