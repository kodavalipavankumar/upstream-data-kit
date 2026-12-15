"""Read the canonical dbt DDL for lab SQL deployment and offline metric checks."""

from dataclasses import dataclass
from pathlib import Path
import re

from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parents[2]
JINJA = Environment(undefined=StrictUndefined, autoescape=False)


@dataclass(frozen=True)
class Target:
    env: str
    release: str

    def __post_init__(self):
        if self.env not in ("DEV", "PROD") or not re.fullmatch(
            r"R[0-9]{4,10}", self.release
        ):
            raise ValueError("environment or release")

    @property
    def db(self):
        return "OILGAS_GOLD_" + self.env

    def schema(self, base):
        if base not in ("MART", "AI", "KNOWLEDGE"):
            raise ValueError(base)
        return f"{self.db}.{base}_{self.release}"

    @property
    def ai(self):
        return self.schema("AI")


def views(target, *, source=None):
    result = {}
    base = ROOT if source is None else Path(source)
    for path in sorted((base / "dbt/models/semantic").rglob("*.sql")):
        raw = path.read_text(encoding="utf8")
        logical = re.search(r"tags=\['(SV\w+)'\]", raw)[1]
        if logical in result:
            raise ValueError("duplicate view")
        name = target.ai + "." + path.stem.upper()
        deps = []

        def ref(model):
            if not re.fullmatch("[a-z_]+", model):
                raise ValueError(model)
            deps.append(target.schema("MART") + "." + model.upper())
            return deps[-1]

        ddl = JINJA.from_string(raw).render(
            config=lambda **kwargs: "", target={"type": "snowflake"}, ref=ref, this=name
        )
        metrics = dict(
            re.findall(
                r"^    f\.(\w+) AS ([^\n]+)",
                ddl.split("\nMETRICS (")[1].split("\n)")[0],
                re.M,
            )
        )
        metrics = {
            k: v.rstrip(",").split(" WITH SYNONYMS")[0] for k, v in metrics.items()
        }
        result[logical] = {
            "name": name,
            "ddl": f"create semantic view {name} {ddl.strip()}",
            "depends": deps,
            "metrics": metrics,
            "description": ddl.split("AI_SQL_GENERATION '")[1].split("'")[0],
        }
    return result


def local_metrics(view):
    """Execute the actual metric expressions over their physical fact grain."""
    table = view["depends"][0].split(".")[-1]
    query = (
        "select "
        + ", ".join(f"{expr} as {k}" for k, expr in view["metrics"].items())
        + f" from mart.{table} f"
    )
    if " AS {{ " in view["ddl"]:
        raise ValueError("unresolved")
    if any(d.endswith(".DIM_SUPPLIER") for d in view["depends"]):
        query += " left join mart.dim_supplier s on s.supplier_key=f.supplier_key"
    return query
