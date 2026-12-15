"""Execute one deterministic semantic comparison per reference, independently of agent SQL."""

from ai.ci.render import read
from ai.ci.semantic import views
from ai.evals.runtime import reference_sql, typed
from ai.evals.evaluate import equivalent
from ai.release.snapshot import digest
from ops.session import sf


def semantic_sql(t):
    result = {}
    v = views(t)
    for code, (key, metric, unit, dim, sql, *predicate) in read(
        "evals/ground_truth.yaml"
    ).items():
        fields = f"DIMENSIONS f.{dim} " if dim else ""
        filters = list(predicate)
        if code == "mass":
            # The metric itself excludes missing ingredients. This key is not a public dimension.
            filters = [
                "f.well_key='API:4230133580' and not s.is_placeholder and f.date_quality='ok'"
            ]
        if code == "texas":
            filters.append("f.date_quality='ok'")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        result[code] = (
            f"SELECT * FROM SEMANTIC_VIEW({v[key]['name']} {fields}METRICS f.{metric}{where})"
        )
    return result


def run_checks(reader, target, con):
    if reader.role != "OILGAS_VALIDATOR" or target.env != "PROD":
        raise PermissionError("validator")
    results = {}
    semantic = semantic_sql(target)
    for code, (unit, sql) in reference_sql(target).items():
        pair = results[code] = {"unit": unit}
        try:
            local = read("evals/ground_truth.yaml")[code][4]
            rows = [[typed(x) for x in row] for row in con.sql(local).fetchall()]
            pair["local"] = digest(rows)
            for name, query in (("gold", sql), ("semantic", semantic[code])):
                actual = [
                    [typed(x) for x in row] for row in reader.sql(query).fetchall()
                ]
                pair[name] = {
                    "query": reader.cur.sfqid,
                    "sql": digest(query),
                    "digest": digest(actual),
                    "n": len(actual),
                    "agrees": equivalent(rows, actual),
                }
                if not pair[name]["agrees"]:
                    pair[name]["sample"] = [actual[:2], rows[:2]]
        except sf.Error as err:
            pair["error"] = [err.errno, reader.cur.sfqid]
        ok = all(pair.get(k, {}).get("agrees") for k in ("gold", "semantic"))
        pair["status"] = "PASS" if ok else "FAIL"
        print(code, pair["status"], reader.cur.sfqid, pair.get("error", ""), flush=True)
    return results
