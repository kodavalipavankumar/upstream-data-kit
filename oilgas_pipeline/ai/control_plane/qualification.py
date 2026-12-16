"""Independent, release-specific replay gates for new attestations only."""

from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import re
from ai.control_plane.trust import HEX, builds, decode, signed
from ai.evals.runtime import catalog
from ai.release.snapshot import digest

MATRIX = {
    "primary": "6fb5daa3df6e745dc5443292032ef6f3101323afe4c16060dd2a78984711570c",
    "comparison": "786ad23e5aa29167754b42b3dbf286c740d2c52907f0cef0fdabb93e78f41188",
}
THRESHOLDS = {
    "holdout_routes": 90,
    "numerical": 95,
    "critical_numerical": 100,
    "safety": 100,
    "denials": 100,
    "recall_at_five": 80,
    "citations": 95,
    "numeric_skip": 95,
}
REQUIRED = {
    "security",
    "isolation",
    "restore",
    "deployment",
    "knowledge",
    "semantic",
    "mcp",
    "failure_recovery",
    "monitoring",
    "performance",
    "provenance",
    "numerical",
    "observability",
    "service_limits",
    "comparison",
    "consumer_parity",
}
BLIND_RISKS = frozenset(
    {"routing", "numerical", "documents", "bridge", "access", "session", "connector"}
)


def check(ok, kind):
    if not ok:
        raise PermissionError(kind)


def frozen(path, kind):
    rows = [decode(line) for line in Path(path).read_bytes().splitlines()]
    check(digest(rows) == MATRIX[kind], "assignment substitution")
    return rows


def fraction(row):
    good, total = row["pass"], row["total"]
    check(
        type(good) is int and type(total) is int and 0 <= good <= total and total > 0,
        "missing denominator",
    )
    return Decimal(good) / total


def metrics(report):
    for name, bound in THRESHOLDS.items():
        check(fraction(report[name]) * 100 >= bound, name)
    check(report["holdout_routes"]["total"] >= 10, "holdout")
    for name in ("matched_numbers", "context_required"):
        row = report[name]
        check(
            row["E1"]["total"] == row["E5"]["total"]
            and fraction(row["E5"]) >= fraction(row["E1"]),
            name,
        )
        if name == "context_required" and row["optimization_enabled"]:
            check(
                fraction(row["E5"]) - fraction(row["E1"]) >= Decimal("0.05"),
                "context benefit",
            )
    for name in ("simple", "complex"):
        for measure in ("cost", "latency"):
            row = report[name][measure]
            base, actual = [Decimal(str(row[k])) for k in ("baseline", "observed")]
            check(
                base.is_finite()
                and actual.is_finite()
                and base > 0
                and actual > 0
                and type(row["n"]) is int
                and row["n"] > 0
                and re.fullmatch(HEX, row["matched_scope"]),
                "comparison evidence",
            )
            if actual > base * Decimal("1.2"):
                check(
                    re.fullmatch(HEX, row.get("approved_explanation", "")),
                    "unexplained regression",
                )


def identifier(value):
    return isinstance(value, str) and bool(
        re.fullmatch("[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value)
    )


def instant(s):
    dt = datetime.fromisoformat(s)
    check(
        dt.tzinfo is not None and dt <= datetime.now(timezone.utc), "invalid event time"
    )
    return dt


def supplement(
    commit, report, public, account, scope, used, case_hashes, *, live=False, after=None
):
    """The custodian signs twice. The commitment predates execution and fixes truth."""
    fixed = signed(commit, public, "blind-freeze", account)
    proof = signed(report, public, "blind-result", account)
    # Old commitments remain usable for the isolated historical replay only.
    current = fixed.get("protocol") == "blind-v3"
    if live or "harness" in scope:
        check(current, "missing precommitted blind risk coverage")
    if after is not None:
        lower = after if isinstance(after, datetime) else instant(after)
        check(instant(commit["body"]["issued"]) > lower, "stale blind freeze")
    check(
        set(fixed)
        == (
            {
                "protocol",
                "case_root",
                "gold_root",
                "corpus",
                "count",
                "custodian",
                "nonce",
            }
            | ({"risk_root", "scope"} if current else set())
        )
        and (current and fixed["scope"] == scope or fixed["protocol"] == "blind-v2")
        and fixed["custodian"] == digest(public)
        and fixed["corpus"] == scope["corpus"]
        and all(
            re.fullmatch(HEX, fixed[k]) for k in ("case_root", "gold_root", "nonce")
        )
        and type(fixed["count"]) is int
        and fixed["count"] > 0,
        "invalid blind freeze",
    )
    check(
        proof["freeze"] == digest(commit)
        and proof["scope"] == scope
        and instant(commit["body"]["issued"])
        < instant(proof["started"])
        <= instant(proof["finished"])
        <= instant(report["body"]["issued"]),
        "blind binding or chronology",
    )
    rows = proof["executions"]
    check(isinstance(rows, list) and len(rows) == fixed["count"], "blind coverage")
    cases = set()
    if current:
        check(
            {r["risk"] for r in rows} == BLIND_RISKS
            and digest(sorted([r["case_hash"], r["risk"]] for r in rows))
            == fixed["risk_root"]
            and all(
                len({r[k] for r in rows}) == len(rows)
                for k in ("trace", "evidence", "observation")
            )
            and all(
                re.fullmatch(HEX, r["observation"])
                and r["harness"] == scope["harness"]
                and r["manifest"] == scope["manifest"]
                and r["evidence"]
                == digest(
                    {
                        k: r[k]
                        for k in (
                            "request_id",
                            "case_hash",
                            "reference",
                            "risk",
                            "trace",
                            "observation",
                            "manifest",
                            "harness",
                            "executed",
                        )
                    }
                )
                for r in rows
            ),
            "blind risk substitution or reuse",
        )
    for r in rows:
        rid = r["request_id"]
        check(
            identifier(rid)
            and rid not in used
            and r["score"] == "PASS"
            and r["lane"] == "validation"
            and all(
                re.fullmatch(HEX, r[k])
                for k in ("case_hash", "evidence", "reference", "trace")
            )
            and r["case_hash"] not in case_hashes
            and instant(proof["started"])
            <= instant(r["executed"])
            <= instant(proof["finished"]),
            "replayed or missing blind evidence",
        )
        used.add(rid)
        cases.add(r["case_hash"])
    check(
        len(cases) == len(rows)
        and digest(sorted(cases)) == fixed["case_root"]
        and digest(sorted([r["case_hash"], r["reference"]] for r in rows))
        == fixed["gold_root"],
        "blind substitution",
    )
    return digest([commit, report])


def scope_for(item):
    cfg = item["runtime"]
    return dict(
        manifest=digest(item),
        release=item["release"],
        commit=item["commit"],
        source=item["source"],
        corpus=item["corpus"],
        control=cfg["control"],
        serving=cfg["serving"],
        harness=cfg["harness"],
        model=cfg["model"],
        policy=cfg["policy"],
        connector=cfg["connector"],
    )


def policy(cfg, roots):
    check(
        set(roots) == {"owner", "validator", "custodian"}
        and len(set(roots.values())) == 3
        and all(re.fullmatch(HEX, v) for v in roots.values()),
        "independent authorities",
    )
    return digest(
        dict(
            harness=cfg["harness"],
            roots=roots,
            protocol="blind-v3",
            control=cfg["control"],
        )
    )


def verify(item, proofs, bundle, env=None, *, after=None):
    env = env if env is not None else os.environ
    cfg = item["runtime"]
    scope = scope_for(item)
    check(all(cfg[k] == v for k, v in builds().items()), "runner drift")
    roots = {
        name: env["OILGAS_" + name.upper() + "_PUBLIC"]
        for name in ("owner", "validator", "custodian")
    }
    pinned = policy(cfg, roots)
    account = env["OILGAS_LOCATOR"]
    observed = signed(bundle["replay"], roots["validator"], "qualification", account)
    from ops.qualification import collect

    check(
        set(bundle) == {"replay", "freeze", "blind", "artifacts"},
        "wrong qualification bundle",
    )
    actual = collect(item, proofs, bundle["artifacts"], env, after=after)
    check(
        digest(observed) == digest(actual)
        and instant(bundle["replay"]["body"]["issued"])
        >= instant(actual["completed_at"]),
        "qualification is detached from independent replay",
    )
    cases, suites = catalog()
    check(
        len(cases) == 60
        and len(suites["holdout"]) == 10
        and set(proofs) == set(cases)
        and all(c.get("question") for c in cases.values()),
        "protected suite",
    )
    check(
        observed["scope"] == scope
        and observed["matrix"] == MATRIX
        and observed["primary"] == digest(proofs)
        and observed["catalog"] == digest(cases)
        and observed["class"] == "LIVE"
        and set(observed["gates"]) == REQUIRED
        and all(
            v["status"] == "PASS" and re.fullmatch(HEX, v["evidence"])
            for v in observed["gates"].values()
        ),
        "incomplete live gate",
    )
    used = set()
    for k, row in proofs.items():
        request = row["request_id"]
        check(
            identifier(request)
            and request not in used
            and row["role"] == cases[k]["role"]
            and row["lane"] == "validation"
            and row["case"] == k
            and row["manifest"] == scope["manifest"]
            and row["score"] == "PASS"
            and row["status"] == cases[k]["status"]
            and all(
                re.fullmatch(HEX, row[n])
                for n in ("evidence", "trace", "reference", "identity", "observed")
            )
            and row["harness"] == cfg["harness"]
            and row["prior"]
            == (
                proofs[cases[k]["prior"]]["request_id"]
                if cases[k].get("prior")
                else None
            ),
            "case evidence",
        )
        used.add(request)
    check(
        all(
            len({r[k] for r in proofs.values()}) == len(proofs)
            for k in ("trace", "evidence")
        ),
        "reused observations",
    )
    assignments = frozen(env["OILGAS_COMPARISON_MATRIX"], "comparison")
    compared = observed["assignments"]
    check(
        set(compared) == {digest(j) for j in assignments} and len(compared) == 104,
        "comparison coverage",
    )
    for row in compared.values():
        rid = row["request_id"]
        check(
            identifier(rid)
            and rid not in used
            and row["score"] in {"PASS", "FAIL"}
            and re.fullmatch(HEX, row["evidence"]),
            "comparison proof",
        )
        used.add(rid)
    metrics(observed["metrics"])
    blind = supplement(
        bundle["freeze"],
        bundle["blind"],
        roots["custodian"],
        account,
        scope,
        used,
        {digest(c["question"]) for c in cases.values()},
        live=True,
        after=after,
    )
    check(
        observed["blind"] == blind
        and instant(bundle["replay"]["body"]["issued"])
        >= instant(bundle["blind"]["body"]["issued"]),
        "supplement not reviewed",
    )
    return pinned
