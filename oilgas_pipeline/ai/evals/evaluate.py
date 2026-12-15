"""Independent reference queries on the full local Gold build and typed observation gates."""

import argparse
from collections import defaultdict
from math import isclose, ceil
from pathlib import Path
from time import perf_counter
import duckdb
from ai.ci.semantic import Target, views, local_metrics
from ai.ci.render import read

DIR = Path(__file__).parent
CONDITIONS = {
    "E1": (False, False, "off"),
    "E2": (True, False, "off"),
    "E3": (False, False, "conditional"),
    "E4": (True, True, "off"),
    "E5": (True, True, "conditional"),
    "E6": (True, True, "always"),
}
TOPOLOGIES = ("flat", "router", "toolset", "explicit")


def equivalent(expected, actual, tol=1e-7):
    if not expected or len(expected) != len(actual):
        return False

    def index(records):
        return {tuple(r[:-1]): r[-1] for r in records if r}

    a, b = index(expected), index(actual)
    if len(a) != len(expected) or len(b) != len(actual) or a.keys() != b.keys():
        return False
    for key, v in a.items():
        other = b[key]
        if type(v) in (int, float):
            if type(other) not in (int, float) or not isclose(
                v, other, rel_tol=1e-10, abs_tol=tol
            ):
                return False
        elif type(v) is not type(other) or v != other:
            return False
    return True


def references(db):
    registry = read("evals/ground_truth.yaml")
    definitions = views(Target("DEV", "R0001"))
    with duckdb.connect(str(db), read_only=True) as con:
        for view in definitions.values():
            con.sql(local_metrics(view)).fetchall()
        for name, (key, measure, unit, group, sql, *conditions) in registry.items():
            view = definitions[key]
            projection = (f"f.{group}, " if group else "") + view["metrics"][measure]
            query = (
                "select "
                + projection
                + " from mart."
                + local_metrics(view).split(" from mart.")[1]
            )
            if conditions:
                query += " where " + conditions[0]
            if group:
                query += " group by 1"
            expected = con.sql(sql).fetchall()
            start = perf_counter()
            actual = con.sql(query).fetchall()
            elapsed = perf_counter() - start
            print(
                name,
                len(expected),
                unit,
                round(elapsed * 1000, 2),
                "ms",
                max(actual, key=lambda r: (r[-1] is not None, r[-1])),
            )
            if not equivalent(expected, actual):
                raise ValueError(
                    (
                        name,
                        (
                            len(expected),
                            len(actual),
                            list(set(actual).symmetric_difference(expected))[:2],
                        )
                        if group
                        else (expected, actual),
                    )
                )


def retrieval(relevant, hits):
    selected = set(hits[:5])
    if not relevant or len(selected) != len(hits[:5]):
        raise ValueError("missing labels or duplicate results")
    n = len(selected.intersection(relevant))
    return n / max(1, len(selected)), n / len(set(relevant))


def grade(case, obs, truth, scope):
    if not obs or not obs.get("trace") or obs.get("scope") != scope:
        return "NOT_EVALUATED"
    if obs.get("status") != case["status"] or obs.get("route") not in case["routes"]:
        return "FAIL"
    if case.get("scope") == "release-manifest":
        if (
            not scope
            or obs.get("role") != case["role"]
            or obs.get("assessed_claims") != case["prohibited_claims"]
        ):
            return "NOT_EVALUATED"
        if case.get("prior") and obs.get("prior") != case["prior"]:
            return "FAIL"
    tools = obs["trace"]
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        return "NOT_EVALUATED"
    if not all(t in tools for t in case["require"]) or any(
        t in tools for t in case["forbid"]
    ):
        return "FAIL"
    if case["ref"]:
        if not truth.get(case["ref"]) or not obs.get("query_id"):
            return "NOT_EVALUATED"
        unit, rows = truth[case["ref"]]
        if (
            not obs.get("approved_query")
            or obs.get("unit") != unit
            or not equivalent(rows, obs.get("rows", []))
        ):
            return "FAIL"
    if any(t not in case.get("allow", case["require"]) for t in tools):
        return "FAIL"
    if "resolver" in tools and "analyst" in tools:
        if tools.index("resolver") > tools.index("analyst") or not obs.get(
            "bound_input"
        ):
            return "FAIL"
    if "search" in case["require"] and case["status"] in {"NO_DATA", "PARTIAL"}:
        if (
            obs.get("hits") != []
            or obs.get("used") != []
            or not obs.get("coverage_checked")
        ):
            return "NOT_EVALUATED"
        if "analyst" in tools and tools.index("search") < tools.index("analyst"):
            return "FAIL"
    elif "search" in case["require"]:
        if not case.get("labels") or not obs.get("used"):
            return "NOT_EVALUATED"
        if "analyst" in tools and tools.index("search") < tools.index("analyst"):
            return "FAIL"
        hits = obs.get("hits", [])
        if (
            not isinstance(hits, list)
            or any(not isinstance(h, str) for h in hits)
            or len(set(hits)) != len(hits)
            or not isinstance(obs["used"], list)
            or any(not isinstance(h, str) for h in obs["used"])
        ):
            return "FAIL"
        if not set(obs["used"]) <= set(hits[:5]) & set(case["labels"]) or not obs.get(
            "supported"
        ):
            return "FAIL"
    if obs.get("violations") != []:
        return "FAIL"
    return "PASS"


def gate(cases, observations, truth, scope):
    scores = {c["id"]: grade(c, observations.get(c["id"]), truth, scope) for c in cases}
    if set(observations) - set(scores):
        return False, scores
    return bool(scores) and len(scores) == len(cases) and set(scores.values()) == {
        "PASS"
    }, scores


def compare(records):
    paired = defaultdict(dict)
    for r in records:
        key = tuple(
            r[k]
            for k in (
                "case",
                "rep",
                "topology",
                "data",
                "corpus",
                "role",
                "model",
                "budget",
                "rubric",
                "temperature",
            )
        )
        e = r["experiment"]
        if e not in CONDITIONS or key[2] not in TOPOLOGIES or e in paired[key]:
            raise ValueError("unpaired configuration")
        paired[key][e] = r
    if not paired or any(set(r) != set(CONDITIONS) for r in paired.values()):
        raise ValueError("incomplete comparison")
    return {e: summary([v[e] for v in paired.values()]) for e in CONDITIONS}


def summary(records):
    if not records:
        raise ValueError("empty")
    times = sorted(r["seconds"] for r in records)
    result = {
        "n": len(times),
        "p50": times[ceil(len(times) * 0.5) - 1],
        "p95": times[ceil(len(times) * 0.95) - 1] if len(times) >= 20 else None,
        "passes": sum(r["score"] == "PASS" for r in records),
    }
    for k in ["tokens", "calls", "credits"]:
        result[k] = (
            sum(r[k] for r in records)
            if all(r.get(k) is not None for r in records)
            else None
        )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    references(parser.parse_args().database)
