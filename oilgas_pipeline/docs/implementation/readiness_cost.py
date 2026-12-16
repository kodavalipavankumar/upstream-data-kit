"""Read-only private reconciliation and transparent scenario arithmetic.

Run from oilgas_pipeline, with the private receipt archive present. No remote
access, identity activation, quota checks, mutation or chargeable execution.
"""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ai.evals.runtime import catalog, matrix  # noqa: E402
from ai.release.snapshot import sha  # noqa: E402
from ops.experiments import assignments  # noqa: E402
from ops.limits import Budget  # noqa: E402
from ops.usage import rollup  # noqa: E402

RUN = ROOT / "reports/runtime"


def read(name):
    return json.loads((RUN / (name + ".json")).read_bytes())


def check(condition):
    if not condition:
        raise ValueError("incomplete or conflicting private cost evidence")


def observations():
    ids = set()
    for path in RUN.glob("queries*.jsonl"):
        for idx, line in enumerate(path.read_bytes().splitlines(), 1):
            if path.name == "queries.jsonl" and idx == 988 and line == b"734}":
                continue  # documented legacy journal fragment, not evidence
            row = json.loads(line)
            if row["code"] == "OK":
                ids.add(row["query_id"])

    def timestamp(name):
        return datetime.fromisoformat(read(name)["rows"][0]["observed_at"])

    batches = [path.stem[:-2] for path in RUN.glob("meterHardening*-0.json")]
    prefix = max(batches, key=lambda n: timestamp(n + "-0"))
    meter = rollup(RUN, prefix)
    auxiliary = "senseMeter"
    newest = max((prefix + "-0", auxiliary + "-1"), key=timestamp)
    balance = read(newest)["rows"][0]
    rate_name = auxiliary + "-2" if newest == auxiliary + "-1" else prefix + "-5"
    rates = [
        D(row["effective_rate"])
        for row in read(rate_name)["rows"]
        if row["currency"] == "USD"
        and row["date"] == balance["date"]
        and row["rating_type"] == "COMPUTE"
    ]
    check(
        rates
        and min(rates) > 0
        and balance["currency"] == "USD"
        and D(balance["capacity_balance"])
        == D(balance["on_demand_consumption_balance"])
        == 0
    )
    setup = max(
        (
            read(path.stem)
            for path in RUN.glob("readiness-*.json")
            if "monitor" in read(path.stem)
        ),
        key=lambda d: datetime.fromisoformat(d["utc"]),
    )
    check(setup["query"] in ids)
    for key in (newest, rate_name, prefix + "-0", prefix + "-1", prefix + "-6"):
        check(read(key)["query"] in ids)
    monitor = setup["monitor"]
    quota = D(monitor["credit_quota"])
    spent = D(monitor["used_credits"])
    first = D(monitor["suspend_at"].rstrip("%")) * quota / 100
    stop = D(monitor["suspend_immediately_at"].rstrip("%")) * quota / 100

    ledger = RUN / "continuation.sqlite"
    before = sha(ledger)
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        n, gross = db.execute(
            "select count(*),sum(amount) from reservations"
        ).fetchone()
        check(
            all(
                qid in ids
                for (qid,) in db.execute(
                    "select evidence from metered_windows union select evidence from service_settlements"
                )
            )
        )
        holds = {k: D(v) / 1000 for k, v in Budget.tally(db).items()}
    check(sha(ledger) == before)
    # Preserve the historical 0.330 compute headroom plus the later observed
    # monitor drift. No mutation or additional settlement from this report.
    delta = max(D(0), spent + D(".330") - holds["warehouse"])
    pool = (
        D(balance["free_usage_balance"]) / max(rates)
        - sum(holds.values())
        - D(1)
        - delta
    )
    result = dict(
        extracted=balance["observed_at"],
        date=balance["date"],
        free_usd=balance["free_usage_balance"],
        rate=max(rates),
        invoice_time=timestamp(prefix + "-0").isoformat(),
        billed=meter["account_billed_credits"],
        services=meter["billed_by_service"],
        agent=meter["diagnostics"]["agent"],
        reservations=n,
        gross=D(gross) / 1000,
        net=holds,
        net_total=sum(holds.values()),
        adjustment=delta,
        scenario_pool=pool,
        monitor_time=setup["utc"],
        monitor_used=spent,
        standard_suspend=first,
        immediate_suspend=stop,
        margin=first - spent,
        ledger=before,
    )
    return result, ids


def estimates(ids):
    """Observed gaps in distinct account estimates, not prices per invocation."""
    counters = {}
    roles = set()
    for path in RUN.glob("*.json"):
        if path.stat().st_size > 2_000_000:
            continue
        doc = json.loads(path.read_bytes())
        if not isinstance(doc, dict):
            continue
        if isinstance(doc.get("answer"), dict):
            entries = [
                (
                    doc.get("query"),
                    doc.get("role"),
                    doc["answer"].get("metadata", {}).get("usage"),
                )
            ]
        elif isinstance(doc.get("manifest"), dict) and isinstance(
            doc.get("receipts"), dict
        ):
            entries = [
                (r.get("query"), doc["manifest"].get("role"), r.get("usage"))
                for r in doc["receipts"].values()
                if isinstance(r, dict) and r.get("agent")
            ]
        else:
            continue
        for q, role, usage in entries:
            for limit in (usage or {}).get("limits", []):
                if limit.get("name") != "trial_account_estimated_credits":
                    continue
                observation = (D(str(limit["usage"])), D(str(limit["limit"])))
                check(q and role and counters.setdefault(q, observation) == observation)
                roles.add(role)
    values = sorted(set(x[0] for x in counters.values()))
    limits = {x[1] for x in counters.values()}
    check(len(limits) == 1 and len(values) > 1)
    cap = limits.pop()
    steps = sorted(y - x for x, y in zip(values, values[1:]))
    return dict(
        observations=len(counters),
        journal_links=len(ids & counters.keys()),
        roles=len(roles),
        peak=values[-1],
        limit=cap,
        remaining=cap - values[-1],
        gaps=[steps[(len(steps) - 1) * i // 100] for i in (25, 50, 95)],
    )


def project(counter, blind_per_release, continuation=False):
    # Inherit the measured sensitivities used by cost_audit.estimate().
    bands = [
        (".04", ".08", ".105", ".06", 10),
        (".107", ".19", ".2915", ".1033", 20),
        (".145", ".30", ".35", ".18", 30),
    ]
    jobs = assignments()
    dev = Counter()
    seen = set()
    for label in ("matched15k", "held15n"):
        for row in read(label + "-evidence")["timings"].values():
            idx = row["index"]
            check(row["job"] == jobs[idx])
            seen.add(idx)
            dev[row["job"]["topology"]] += 1
    check(len(seen) == len(jobs) == 104)
    dev["direct"] += dev.pop("explicit")
    cases, suites = catalog()
    primary = list(matrix(release=True))
    denied = sum(cases[j["case"]]["status"] == "DENIED" for j in primary)
    ordinary = sum(
        cases[j["case"]]["status"] != "DENIED"
        and "MCP" not in cases[j["case"]]["routes"]
        for j in primary
    )
    check(len(primary) == 60 and ordinary + denied + 1 == 60)
    smoke = sum(cases[k]["status"] != "DENIED" for k in suites["post_promote"])
    stages = {
        "deterministic builds and checks": (dict(), ".77"),
        "A primary turns": (dict(router=ordinary), "0"),
        "B primary turns": (dict(router=ordinary), "0"),
        "denial probes and connector": (dict(router=2 * denied + 2), "0"),
        "transition validation and smoke": (dict(router=(3 if continuation else 2) * 3 * smoke), "0"),
        "independent endpoints": (dict(direct=12), "0"),
        "matched DEV refresh": (dict(dev), "0"),
        "three delivery paths refresh": (dict(direct=12), "0"),
    }
    if continuation:
        # Separate B when serving changes invalidate comparison or delivery joins.
        # Model every denial at success cost. The actual goal is zero AI work
        # for requests denied by access policy.
        stages["B matched DEV refresh"] = (dict(dev), "0")
        stages["B three delivery paths refresh"] = (dict(direct=12), "0")
        stages["negative native and inference paths"] = (dict(router=2 * 2 * 5), "0")
        check(blind_per_release is not None and blind_per_release >= 7)
    if blind_per_release is not None:
        check(blind_per_release > 0)
        stages["two blind supplements"] = (dict(router=2 * blind_per_release), "0")
    result = {}
    for name, (calls, fixed) in stages.items():
        count = sum(calls.values())
        cost = []
        for *rates, seconds in bands:
            rates = dict(zip(("direct", "router", "flat", "toolset"), map(D, rates)))
            cost.append(
                sum(n * rates[k] for k, n in calls.items())
                + D(fixed)
                + D(count * seconds) / 3600
            )
        result[name] = dict(
            calls=count,
            workload=calls,
            cost=cost,
            feature_proxy=[n * count for n in counter["gaps"]],
        )
    for key in ("cost", "feature_proxy"):
        result[key + "_total"] = [
            sum(v)
            for v in zip(*(r[key] for r in result.values() if isinstance(r, dict)))
        ]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blind-per-release", type=int)
    parser.add_argument("--continuation", action="store_true")
    args = parser.parse_args()
    data, ids = observations()
    counter = estimates(ids)
    data.update(feature=counter, scenarios=project(counter, args.blind_per_release, args.continuation))
    print(json.dumps(data, default=str, sort_keys=True, indent=2))
