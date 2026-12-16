"""Prove a single Snowflake SELECT belongs to the selected semantic contract.

The AST subset is a single SEMANTIC_VIEW or a standard AGG(metric) query with
optional lossless presentation CTE, one logical projection per output, exact
logical grain and mandatory predicates. Only conjunction order, explicit table
qualification and projection aliases may vary. DISTINCT facts use their
separate deterministic grammar. Nothing parsed here is submitted to Snowflake.
"""

import re
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from ai.orchestration.capabilities import tokens


def _require(test):
    if not test:
        raise ValueError("unapproved statement")


def _only(node, *keys):
    _require(all(k in keys or v is None or v == [] for k, v in node.args.items()))


def _read(sql):
    try:
        (root,) = parse(sql, read="snowflake")
    except (SqlglotError, RecursionError) as exc:
        raise ValueError("unsupported SQL grammar") from exc
    _require(isinstance(root, exp.Select))
    for node in root.walk():
        _require(not node.comments)
        if isinstance(node, exp.Identifier):
            _require(re.fullmatch("[_A-Za-z][_A-Za-z0-9]*", node.name))
            _require(not node.quoted or node.name == node.name.upper())
            node.set("quoted", False)
            node.set("this", node.name.lower())
    return root


def _alias(expression):
    if isinstance(expression, exp.Alias):
        _only(expression, "this", "alias")
        return expression.this, expression.alias
    if isinstance(expression, exp.Agg) and isinstance(expression.this, exp.Column):
        return expression, expression.sql(dialect="snowflake").lower()
    _require(isinstance(expression, exp.Column))
    return expression, expression.name


def _project(select, inputs):
    if len(select.expressions) == 1 and isinstance(select.expressions[0], exp.Star):
        _only(select.expressions[0])
        return inputs
    aliases = []
    for e, col in zip(select.expressions, inputs, strict=True):
        value, alias = _alias(e)
        _require(
            isinstance(value, exp.Column) and not value.table and value.name == col
        )
        _only(value, "this")
        aliases.append(alias)
    _require(len(aliases) == len(set(aliases)) and all(aliases))
    return aliases


def _tail(select, labels):
    order = select.args.get("order")
    result = []
    if order:
        _only(order, "expressions")
        for term in order.expressions:
            _only(term, "this", "desc", "nulls_first")
            ref = term.this
            if isinstance(ref, exp.Literal) and ref.is_int:
                index = int(ref.this) - 1
                _require(0 <= index < len(labels))
            else:
                _require(isinstance(ref, exp.Column))
                _only(ref, "this")
                index = labels.index(ref.name)
            result.append(
                (index, bool(term.args.get("desc")), term.args.get("nulls_first"))
            )
    limit = select.args.get("limit")
    if limit:
        _only(limit, "expression")
        _require(isinstance(limit.expression, exp.Literal) and limit.expression.is_int)
    return result, int(limit.expression.this) if limit else None


def _normal(value, refs):
    if value is None:
        return ""

    def resolve(node):
        if isinstance(node, exp.Column):
            _only(node, "this", "table")
            _require(
                node.name in refs and (not node.table or node.table == refs[node.name])
            )
            node.set("table", None)
        if isinstance(node, exp.Paren):
            return node.this
        return node

    expr = value.copy()
    _require(
        not any(
            isinstance(
                x,
                (
                    exp.Query,
                    exp.Subquery,
                    exp.Star,
                    exp.Anonymous,
                    exp.Window,
                    exp.AggFunc,
                ),
            )
            for x in expr.walk()
        )
    )
    # Resolve columns first. transform() does not descend into replacements.
    for column in expr.find_all(exp.Column):
        resolve(column)
    if isinstance(expr, exp.Paren):
        expr = expr.this
    # Use the Snowflake generator to normalize documented DATE literal/cast
    # syntax. Do not strip arithmetic parentheses or simplify predicates.
    return expr.sql(dialect="snowflake")


def _predicates(expr, refs):
    if isinstance(expr, exp.Paren):
        return _predicates(expr.this, refs)
    if isinstance(expr, exp.And):
        return sorted(_predicates(expr.this, refs) + _predicates(expr.expression, refs))
    return [_normal(expr, refs)] if expr is not None else []


def _signature(root, expected, refs):
    inner = root
    if cte := root.args.get("with_"):
        _only(root, "with_", "expressions", "from_", "order", "limit")
        _only(cte, "expressions")
        (definition,) = cte.expressions
        _only(definition, "this", "alias")
        _only(definition.args["alias"], "this")
        _require(isinstance(definition.this, exp.Select))
        alias = root.args["from_"].this
        _require(isinstance(alias, exp.Table) and alias.name == definition.alias)
        _only(alias, "this")
        inner = definition.this
    _only(inner, "expressions", "from_", "order", "limit", "group", "where")
    source = inner.args["from_"].this
    _require(isinstance(source, exp.Table))
    dims = []
    metrics = []
    labels = []
    if isinstance(source.this, exp.SemanticView):
        _only(source, "this")
        _only(inner, "expressions", "from_", "order", "limit")
        sv = source.this
        _only(sv, "this", "dimensions", "metrics", "where")
        _require(sv.this == expected.this)
        for key, group in (("dimensions", dims), ("metrics", metrics)):
            for entry in sv.args.get(key, []):
                value, label = _alias(entry)
                group.append(_normal(value, refs))
                labels.append(label)
        _require(len(labels) == len(set(labels)))
        labels = _project(inner, labels)
        where = sv.args.get("where")
    else:
        _require(source == expected.this)
        n = len(expected.args.get("dimensions", []))
        group = inner.args.get("group")
        _require(bool(n) == bool(group))
        if group:
            _only(group, "expressions")
            _require(len(group.expressions) == n)
        for i, entry in enumerate(inner.expressions):
            value, label = _alias(entry)
            labels.append(label)
            if i < n:
                dims.append(_normal(value, refs))
                g = group.expressions[i]
                _require(
                    isinstance(g, exp.Literal)
                    and g.is_int
                    and int(g.this) == i + 1
                    or _normal(g, refs) == dims[-1]
                )
            else:
                _require(isinstance(value, exp.Agg))
                _only(value, "this")
                metrics.append(_normal(value.this, refs))
        where = inner.args["where"].this if inner.args.get("where") else None
    _require(len(labels) == len(set(labels)))
    tail = _tail(inner, labels)
    if inner is not root:
        labels = _project(root, labels)
        outer = _tail(root, labels)
        _require(tail == ([], None) or outer == ([], None))
        if outer != ([], None):
            tail = outer
    return (dims, metrics, _predicates(where, refs), tail), labels


def prove(statement, query):
    sql = statement.strip().removesuffix(";")
    # Restrict lexer constructs before parsing. Quoted names must be canonical
    # uppercase (case-sensitive Snowflake identifiers). SQL strings stay atomic.
    lex = re.sub(
        r"""(?:'(?:''|[^'\\])*'|"([A-Z_][A-Z0-9_]*)")""",
        lambda m: m[1] or m[0],
        sql,
    )
    lexemes = tokens(lex.replace("::", " . "))
    _require(len(lexemes) < 5000)
    if len(query.semantic) == 1 and "select distinct" in query.semantic[0]:
        _require(tokens(sql) == tokens(query.semantic[0]))
        return list(query.columns)
    try:
        root = _read(query.semantic[0])
        expected = root.args["from_"].this.this
        refs = {}
        for col in expected.find_all(exp.Column):
            _require(col.table and refs.setdefault(col.name, col.table) == col.table)
        wanted, _ = _signature(root, expected, refs)
        actual, labels = _signature(_read(sql), expected, refs)
        _require(actual == wanted and len(labels) == len(query.columns))
        return labels
    except (
        AttributeError,
        IndexError,
        TypeError,
        KeyError,
        SqlglotError,
        RecursionError,
    ) as exc:
        raise ValueError("incomplete or unsupported statement") from exc
