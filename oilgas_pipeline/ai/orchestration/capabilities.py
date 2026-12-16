"""Build a release asset from the candidate's own semantic definitions.

The runtime uses the sealed JSON, never Jinja, source files or dynamic discovery
against another namespace. This parser accepts only the project's DDL dialect.
"""

from collections import deque
from pathlib import Path
import re

import yaml

from ai.ci.semantic import ROOT, views
from ai.release.snapshot import digest


TOKEN = re.compile(
    r"""'(?:''|[^'\\])*'|[A-Za-z_]\w*|\d+(?:\.\d+)?|<>|>=|<=|!=|\|\||[.,()=<>*/+-]""",
    re.ASCII,
)


def tokens(sql):
    """Keep strings atomic and reject non-grammar input, including comments."""
    pos = 0
    result = []
    while pos < len(sql):
        if sql[pos].isspace():
            pos += 1
            continue
        match = TOKEN.match(sql, pos)
        if not match or sql.startswith(("--", "/*"), pos):
            raise ValueError("unsupported SQL token")
        value = match[0]
        result.append(value if value.startswith("'") else value.lower())
        pos = match.end()
    return result


def _name(value):
    if not re.fullmatch("[a-z_][a-z0-9_]*", value):
        raise ValueError("identifier")
    return value


def _literal(value):
    if not value.startswith("'"):
        raise ValueError("literal")
    return value[1:-1].replace("''", "'")


def _expect(stream, *words):
    for expected in words:
        if not stream or stream.popleft() != expected:
            raise ValueError("semantic declaration")


def _clause(stream):
    """Extract a list without splitting function calls, lists or quoted literals."""
    _expect(stream, "(")
    entries, current, depth = [], deque(), 0
    while stream:
        item = stream.popleft()
        if not depth and item in (",", ")"):
            if not current:
                raise ValueError("empty declaration")
            entries.append(current)
            current = deque()
            if item == ")":
                return entries
        else:
            depth += int(item == "(") - int(item == ")")
            current.append(item)
    raise ValueError("unterminated declaration")


def _columns(stream):
    return [_name(col) for (col,) in _clause(stream)]


def _insert(dest, name, value):
    if name in dest:
        raise ValueError("duplicate declaration")
    dest[name] = value


def _field(item, tables):
    table = _name(item.popleft())
    _expect(item, ".")
    field = _name(item.popleft())
    if table not in tables:
        raise ValueError("unknown table")
    named = False
    if item[0] == "labels":
        _expect(item, "labels", "=", "(", "filter", ")")
        named = True
    _expect(item, "as")
    expression = []
    while item and item[0] != "with":
        expression.append(item.popleft())
    if not expression or any(
        x in expression
        for x in ("select", "environment", "from", "call", "join", "union")
    ):
        raise ValueError("unsupported expression")
    for n, tok in enumerate(expression):
        if tok == "." and (
            n == 0
            or expression[n - 1] not in tables
            or n > 1
            and expression[n - 2] == "."
        ):
            raise ValueError("foreign expression")
    aliases = []
    if item:
        _expect(item, "with", "synonyms")
        aliases = [_literal(s) for (s,) in _clause(item)]
    return (
        field,
        dict(
            ref=table + "." + field,
            expression=" ".join(expression).replace(" . ", "."),
            aliases=aliases,
        ),
        named,
    )


def describe(source, policy):
    """Check rendered bindings, key cardinality and governed fields as one unit."""
    stream = deque(tokens(source["ddl"]))
    _expect(stream, "create", "semantic", "view", *tokens(source["name"]), "tables")
    tables, joins, filters, verified = {}, {}, {}, {}
    for item in _clause(stream):
        alias = _name(item.popleft())
        _expect(item, "as")
        database = _name(item.popleft())
        _expect(item, ".")
        schema = _name(item.popleft())
        _expect(item, ".")
        obj = ".".join((database, schema, _name(item.popleft())))
        key = []
        if item:
            _expect(item, "primary", "key")
            key = _columns(item)
        if item or obj.upper() not in source["depends"]:
            raise ValueError("unregistered physical table")
        _insert(tables, alias, dict(name=obj.upper(), primary_key=key))
    root = next(iter(tables))
    if stream[0] == "relationships":
        stream.popleft()
        for item in _clause(stream):
            name = _name(item.popleft())
            _expect(item, "as", root)
            local = _columns(item)
            _expect(item, "references")
            other = _name(item.popleft())
            foreign = _columns(item)
            if (
                item
                or other == root
                or len(local) != len(foreign)
                or tables[other]["primary_key"] != foreign
            ):
                raise ValueError("unsafe join")
            _insert(joins, other, dict(name=name, local=local, foreign=foreign))
    if set(joins) != set(tables) - {root}:
        raise ValueError("unbound table")
    fields = {}
    for clause in ("facts", "dimensions", "metrics"):
        fields[clause] = {}
        if stream[0] != clause and clause == "facts":
            continue
        _expect(stream, clause)
        for item in _clause(stream):
            field, data, named = _field(item, tables)
            if item or (named and clause != "dimensions"):
                raise ValueError("field metadata")
            _insert(filters if named else fields[clause], field, data)
    _expect(stream, "comment", "=")
    comment = _literal(stream.popleft())
    _expect(stream, "ai_sql_generation")
    instruction = _literal(stream.popleft())
    if stream:
        _expect(stream, "ai_verified_queries")
        for item in _clause(stream):
            key = _name(item.popleft())
            _expect(item, "as", "(", "question")
            question = _literal(item.popleft())
            _expect(item, "sql")
            statement = _literal(item.popleft())
            _expect(item, ")")
            if item or source["name"] not in statement.upper():
                raise ValueError("verified query binding")
            _insert(
                verified,
                key,
                dict(question_digest=digest(question), sql_digest=digest(statement)),
            )
    dims, metrics = fields["dimensions"], fields["metrics"]
    if (
        stream
        or not policy["grain"]
        or policy["measures"].keys() != metrics.keys()
        or not set(policy.get("required_filters", [])) <= filters.keys()
        or not set(policy.get("disabled", {})) <= metrics.keys()
        or not set(policy.get("date_metrics", [])) <= metrics.keys()
        or not set(policy.get("distinct_sum", {})) <= metrics.keys()
        or not set(policy.get("identity", [])) <= dims.keys()
        or not set(policy.get("documents", {}).values()) <= dims.keys()
        or any(not set(pair) <= metrics.keys() for pair in policy.get("rates", []))
    ):
        raise ValueError("governance drift")
    for field, metric in metrics.items():
        unit = policy["measures"][field]
        if not isinstance(unit, str) or not unit.strip():
            raise ValueError("missing unit")
        metric.update(
            unit=unit,
            type="date" if field in policy.get("date_metrics", []) else "number",
            disabled=policy.get("disabled", {}).get(field, ""),
            derived="/" in tokens(metric["expression"]),
        )
        if field in policy.get("distinct_sum", {}):
            rule = policy["distinct_sum"][field]
            if (
                not set(rule["key"]) <= dims.keys()
                or rule["fact"] not in fields["facts"]
                or any(f["field"] not in dims for f in rule["filters"])
            ):
                raise ValueError("distinct grain")
            metric["distinct_sum"] = rule
    for kind in ("number", "date", "timestamp", "boolean"):
        for k in policy.get(kind + "s", []):
            if k not in dims or "type" in dims[k]:
                raise ValueError("dimension typing")
            dims[k]["type"] = kind
    for k, d in dims.items():
        d.setdefault("type", "text")
        if d["type"] in ("date", "timestamp"):
            d["grains"] = ["month", "quarter", "year"]
            if policy.get("minimum_grain") != "month":
                d["grains"].insert(0, "day")
        if k in policy.get("numeric_units", {}):
            d["unit"] = policy["numeric_units"][k]
        if k in policy.get("values", {}):
            d["values"] = policy["values"][k]
    return dict(
        name=source["name"],
        ddl_digest=digest(source["ddl"]),
        grain=policy["grain"],
        root=root,
        tables=tables,
        joins=joins,
        filters=filters,
        verified=verified,
        policy=instruction,
        description=comment,
        **fields,
        **{
            k: policy.get(k, default)
            for k, default in (
                ("required_filters", []),
                ("rates", []),
                ("identity", []),
                ("documents", {}),
            )
        },
    )


def registry(target, *, source=ROOT):
    """Resolve optional view assignments from the exact release's reviewed commit.

    A proposal cannot remove existing routes, expose stewardship, add tools or
    create joins. Activation still requires the signed, independently read release.
    """
    base = Path(source) / "ai"
    agents = yaml.safe_load((base / "agents/registry.yaml").read_text(encoding="utf8"))
    if int(target.release[1:]) <= 8:
        return agents
    policy = yaml.safe_load(
        (base / "orchestration/semantics.yaml").read_text(encoding="utf8")
    )
    extra = policy.get("bindings_by_release", {}).get(target.release, {})
    bound = {k for a in agents.values() for k in a["views"]}
    for name, entry in extra.items():
        if (
            name not in agents
            or name == "DATA_STEWARD_AGENT"
            or set(entry) != {"views", "purpose"}
            or not isinstance(entry["views"], list)
            or not entry["views"]
            or len(set(entry["views"])) != len(entry["views"])
            or not set(entry["views"]) <= policy["views"].keys() - bound
            or not isinstance(entry["purpose"], str)
            or not entry["purpose"].strip()
        ):
            raise PermissionError("unauthorized view assignment")
        agents[name]["views"] = [*agents[name]["views"], *entry["views"]]
        agents[name]["purpose"] += ". " + entry["purpose"]
        agents[name]["extension"] = entry
        bound.update(entry["views"])
    return agents


def build(target, *, source=ROOT):
    base = Path(source) / "ai"

    def read(name):
        return yaml.safe_load((base / name).read_text(encoding="utf8"))

    policy = read("orchestration/semantics.yaml")
    data = views(target, source=source)
    if policy["version"] != 1 or policy["views"].keys() != data.keys() or not data:
        raise ValueError("semantic policy coverage")
    catalog = {k: describe(v, policy["views"][k]) for k, v in sorted(data.items())}
    services = {
        k: dict(
            name=target.ai + "." + name,
            source=target.schema("KNOWLEDGE") + "." + table,
            attributes=attrs,
        )
        for k, (name, table, attrs) in read("search/service_registry.yaml").items()
    }
    tools = {
        k: {
            field: v[field]
            for field in ("description", "args", "datasets")
            if field in v
        }
        for k, v in read("tools/registry.yaml").items()
    }
    agents = {}
    for name, raw in registry(target, source=source).items():
        if (
            not re.fullmatch("[A-Z][A-Z0-9_]*", name)
            or not set(raw["views"]) <= catalog.keys()
            or not set(raw["search"]) <= services.keys()
            or not set(raw["tools"]) <= tools.keys()
        ):
            raise ValueError("unknown agent capability")
        agents[name] = {
            k: raw[k] for k in ("purpose", "views", "skills", "tools", "search")
        }
    retrieval = read("knowledge/retrieval_policies.yaml")
    return dict(
        version=1,
        namespace=target.ai,
        release=target.release,
        views=catalog,
        agents=agents,
        services=services,
        tools=tools,
        bounds={
            k: retrieval[k]
            for k in ("top_k", "max_context_bytes", "max_terms", "max_evidence_bytes")
        },
    )


def authorized(target, manifest):
    """Only signed assets and authenticated, currently entitled bindings are usable."""
    registry = manifest["capabilities"]
    if (
        registry["version"] != 1
        or digest(registry) != manifest["capability_digest"]
        or registry["namespace"] != target.ai
        or registry["release"] != target.release
        or target.env == "PROD"
        and not manifest.get("review_digest")
    ):
        raise PermissionError("unsealed capability registry")
    scopes = set(manifest["scopes"])
    routes = {}
    for name, pin in sorted(manifest["versions"].items()):
        if name not in registry["agents"]:
            continue
        if name == "DATA_STEWARD_AGENT" and target.env != "DEV":
            raise PermissionError("stewardship is not enrolled")
        if not re.fullmatch(r"VERSION\$(?:[2-9]|[1-9]\d+)", pin):
            raise PermissionError("unpinned capability")
        agent = registry["agents"][name]
        for resource in agent["views"] if "structured" in scopes else []:
            routes[name + "." + resource] = dict(
                agent=name, pin=pin, resource=resource, kind="measurement"
            )
        for resource in agent["search"]:
            if resource in scopes:
                routes[name + "." + resource] = dict(
                    agent=name, pin=pin, resource=resource, kind="citation"
                )
    if not routes:
        raise PermissionError("no enabled routes")
    return routes
