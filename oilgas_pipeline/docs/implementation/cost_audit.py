"""Read-only settlement replay and measured cost sensitivities for the remaining V3 campaign."""

from collections import Counter
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from ai.evals.runtime import matrix, catalog, validate_matrix  # noqa: E402
from ai.release.snapshot import sha, digest  # noqa: E402

RUN = ROOT / "reports/runtime"


def meter(n):
    return json.loads((RUN / f"meter15a-{n}.json").read_bytes())


def audit():
    archive = RUN / "allowance-dec14.sqlite"
    assert (
        sha(archive)
        == "1333c9ec6c22a72225e96bc85d2dbeb87ff176f92aee6b32bf94e17e4fbe0b70"
    )
    ledger = RUN / "allowance.sqlite"
    baseline = RUN / "allowance-at-r0002.sqlite"
    assert (
        sha(baseline)
        == "687e40f7fbef2bef3785442d1c979f0d5f300bd42d0e8beeef83cea38ee94785"
    )
    before = sha(ledger)
    ids = set()
    for file in RUN.glob("queries*.jsonl"):
        for n, line in enumerate(file.read_bytes().splitlines(), 1):
            if file.name == "queries.jsonl" and n == 988 and line == b"734}":
                continue
            record = json.loads(line)
            if record["code"] == "OK":
                ids.add(record["query_id"])
    day = "2026-12-15"
    for i in range(9):
        assert meter(i)["query"] in ids
    amounts = {
        r["service_type"]: D(r["billed"])
        for r in meter(1)["rows"]
        if r["usage_date"] == day
    }
    assert (
        sum(D(r["token_credits"]) for r in meter(3)["rows"]) == amounts["CORTEX_AGENTS"]
    )
    trial = meter(0)["rows"][0]
    assert trial["date"] == day and all(
        D(trial[k]) == 0 for k in ("on_demand_consumption_balance", "capacity_balance")
    )
    print(
        day,
        "USD free",
        trial["free_usage_balance"],
        "account credits billed",
        sum(amounts.values()),
    )
    print(
        "Currency by service",
        [
            (r["service_type"], r["amount"])
            for r in meter(7)["rows"]
            if r["usage_date"] == day
        ],
    )
    warehouse = sum(D(r["compute"]) for r in meter(2)["rows"])
    ai = sum(amounts[k] for k in ("CORTEX_AGENTS", "AI_SERVICES", "SNOWFLAKE_COWORK"))
    index = amounts["CORTEX_SEARCH"] + amounts["AI_FUNCTIONS"]
    observed = dict(
        inference=ai,
        index=index,
        serverless=sum(amounts.values()) - ai - index - warehouse,
    )
    with (
        closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as c,
        closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as old,
    ):
        assert (
            old.execute("select * from reservations order by rowid").fetchall()
            == c.execute(
                "select * from reservations where rowid<=52 order by rowid"
            ).fetchall()
        )
        with closing(
            sqlite3.connect(baseline.as_uri() + "?mode=ro", uri=True)
        ) as original_ledger:
            assert (
                original_ledger.execute(
                    "select * from reservations order by rowid"
                ).fetchall()
                == c.execute(
                    "select * from reservations where rowid<=68 order by rowid"
                ).fetchall()
            )
        raw = dict(
            c.execute("select category,sum(amount) from reservations group by category")
        )
        net = raw.copy()
        marks = c.execute(
            "select cutoff,original,estimate,evidence from metered_windows order by cutoff"
        ).fetchall()
        for stop, original, settled, query in marks:
            assert (
                query in ids
                and original
                == c.execute(
                    "select sum(amount) from reservations where category='warehouse' and rowid<=?",
                    (stop,),
                ).fetchone()[0]
            )
        # Only the latest cumulative monitor reading applies.
        net["warehouse"] -= original - settled
        for kind, stop, original, settled, query in c.execute(
            "select * from service_settlements"
        ):
            assert stop == 52 and query == meter(1)["query"]
            assert (
                original
                == c.execute(
                    "select sum(amount) from reservations where category=? and rowid<=?",
                    (kind, stop),
                ).fetchone()[0]
            )
            assert D(settled - 1) < observed[kind] * 1000 <= settled
            net[kind] -= original - settled
        count = c.execute("select count(*) from reservations").fetchone()[0]
    assert sha(ledger) == before
    from ops.limits import Budget

    from datetime import datetime

    def timestamp(file):
        return datetime.fromisoformat(
            json.loads(file.read_bytes())["rows"][0]["observed_at"]
        )

    complete = (
        p
        for p in RUN.glob("meter15*-0.json")
        if all(
            p.with_name(p.name.removesuffix("-0.json") + f"-{i}.json").is_file()
            for i in range(9)
        )
    )
    prefix = max(complete, key=timestamp).name.removesuffix("-0.json")
    files = [RUN / f"{prefix}-{n}.json" for n in range(9)]
    batch = [json.loads(f.read_bytes()) for f in files]
    assert all(x["query"] in ids for x in batch)
    latest = batch[0]["rows"][0]
    current = Budget.from_trial(files[0], files[6], ledger)
    billed = sum(
        D(x["billed"]) for x in batch[1]["rows"] if x["usage_date"] == latest["date"]
    )
    print(
        latest["observed_at"],
        "free USD",
        latest["free_usage_balance"],
        "daily billed",
        billed,
        "hourly observed",
        sum(D(x["used"]) for x in batch[8]["rows"]),
    )
    assert current.totals() == net
    print(
        count,
        "gross",
        D(sum(raw.values())) / 1000,
        "net milli-credits",
        net,
        "buffer 1.000",
        "headroom",
        D(current.limit - sum(net.values())) / 1000,
    )
    assert sum(net.values()) <= current.limit
    requests = batch[3]["rows"]
    print(
        "Cortex usage",
        len(requests),
        "requests",
        sum(D(r["token_credits"]) for r in requests),
    )
    counter_windows(batch[5]["rows"])
    return net


def counter_windows(history):
    """Join service-reported estimates to actual principals. Keep metering separate."""
    timeline = {}
    for f in RUN.glob("*.json"):
        if f.stat().st_size > 2_000_000:
            continue
        item = json.loads(f.read_bytes())
        if (
            isinstance(item, dict)
            and isinstance(item.get("manifest"), dict)
            and isinstance(item.get("receipts"), dict)
        ):
            for rec in item["receipts"].values():
                if not isinstance(rec, dict) or not rec.get("agent"):
                    continue
                for lim in (rec.get("usage") or {}).get("limits", []):
                    if lim.get("name") == "trial_account_estimated_credits":
                        value = (
                            D(str(lim["usage"])),
                            D(str(lim["limit"])),
                            item["manifest"]["role"],
                        )
                        key = rec["query"]
                        assert (
                            key
                            and value[0] >= 0
                            and value[1] > 0
                            and timeline.setdefault(key, value) == value
                        )
        if not isinstance(item, dict) or not isinstance(item.get("answer"), dict):
            continue
        for lim in (
            item["answer"].get("metadata", {}).get("usage", {}).get("limits", [])
        ):
            if lim.get("name") != "trial_account_estimated_credits":
                continue
            key = item["query"]
            value = (D(str(lim["usage"])), D(str(lim["limit"])), item["role"])
            assert (
                key
                and value[0] >= 0
                and value[1] > 0
                and timeline.setdefault(key, value) == value
            )
    linked = {}
    for q in history:
        key = q["query_id"]
        if key in timeline:
            usage, cap, role = timeline[key]
            assert role == q["role_name"] and q["execution_status"] == "SUCCESS"
            linked[key] = (q["start_time"], role, usage, cap)
    assert timeline and linked
    print(
        "Saved estimates",
        len(timeline),
        "history linked",
        len(linked),
        "first and last starts",
        min(linked.values())[0],
        max(linked.values())[0],
        "roles",
        sorted({r for _, _, r in timeline.values()}),
        "range",
        min(v[0] for v in timeline.values()),
        max(v[0] for v in timeline.values()),
        "reported limits",
        sorted({cap for _, cap, _ in timeline.values()}),
    )


def estimate():
    cases, suites = catalog()
    dev = list(matrix())
    validate_matrix(dev)
    primary = list(matrix(release=True))
    # One full release suite per distinct protected definition, no duplicated DEV-only primary.
    paired = {
        j["case"] for j in dev if j["topology"] != "router" or j["experiment"] != "E5"
    }
    compare = [j for j in dev if j["case"] in paired]
    assert len(primary) == 60 and all(j["role"] == "consumer" for j in compare)
    roles = Counter(c["status"] for c in cases.values())

    # Direct, router, flat, toolset are charged separately. Explicit orchestration pays its child calls.
    def counts(jobs):
        calls = Counter()
        for j in jobs:
            c = cases[j["case"]]
            if c["status"] == "DENIED" or "MCP" in c["routes"]:
                continue  # actual negative and connector probes priced separately
            if j["topology"] == "explicit":
                calls["direct"] += {"OG011": 2, "OG043": 3}.get(c["id"], 1)
            else:
                calls[j["topology"]] += 1 + int(
                    bool(j["prior"])
                    and not any(
                        p["case"] == j["prior"]
                        and all(
                            j[k] == p[k]
                            for k in ("topology", "experiment", "model_slot")
                        )
                        for p in jobs
                    )
                )
        return calls

    primary_calls = counts(primary)
    # Independent DEV specialist observations exist. Keep the sealed suite intact.
    assert primary_calls == {"router": 48}
    functional = primary_calls
    # Two fresh protected definitions. Three transitions including rollback to the first,
    # independent endpoint/connector probes and representative denied agent attempts.
    smoke = sum(cases[k]["status"] != "DENIED" for k in suites["post_promote"])
    release = primary_calls + Counter(
        router=2 * 3 * smoke + 2 * roles["DENIED"] + 2, direct=12
    )
    # Only remove delivered paths after checking the paired receipts.
    delivery = json.loads((RUN / "labresults15d-final.json").read_bytes())
    assert set(delivery) == {"MANUAL", "SQLJOB", "DBTJOB"}
    for path, results in delivery.items():
        calls = [k for k in results if k.startswith("labresults15d-" + path + "-")]
        assert len(calls) == 4
        for k in calls:
            record = json.loads((RUN / (k + ".json")).read_bytes())
            assert record["query"] == results[k][0] and digest(record) == results[k][1]
    comparison = Counter()
    print(
        "DEV unique",
        len(dev),
        "matched work",
        len(compare),
        "release",
        len(primary),
        "primary calls",
        primary_calls,
    )
    # Direct and toolset evidence is sparse. Router allowance includes child activity.
    # CPU seconds are X-Small equivalent. Fixed windows cover deterministic checks and builds.
    bands = [
        (".04", ".08", ".105", ".06", 10),
        (".107", ".19", ".2915", ".1033", 20),
        (".145", ".30", ".35", ".18", 30),
    ]
    totals = [D(0)] * 3
    for group, calls, fixed in (
        ("functional", functional, "0.12"),
        ("security and release", release, "0.65"),
        ("comparison", comparison, "0"),
    ):
        values = []
        for i, (*rates, secs) in enumerate(bands):
            rates = dict(zip(("direct", "router", "flat", "toolset"), map(D, rates)))
            cost = (
                sum(n * rates[k] for k, n in calls.items())
                + D(sum(calls.values()) * secs) / 3600
                + D(fixed)
            )
            totals[i] += cost
            values.append(round(cost, 3))
        print(group, dict(calls), values, "USD midpoint", round(2 * values[1], 2))
    print(
        "incremental credits",
        [round(x, 3) for x in totals],
        "USD",
        [round(2 * x, 2) for x in totals],
    )


if __name__ == "__main__":
    audit()
    estimate()
