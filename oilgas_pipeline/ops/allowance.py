"""Shared trial allowance. Run only on a protected host with a single durable SQLite file.

External prerequisites for local execution
  SNOWFLAKE_ACCOUNT and absolute OILGAS_ALLOWANCE_DB (existing active ledger),
  OILGAS_ALLOWANCE_POLICY (signed JSON), OILGAS_ALLOWANCE_KEY (pinned Ed25519
  public key, 64 hex digits). Legacy adapters additionally take the reviewed
  OILGAS_ALLOWANCE_BINDING SHA. The protected monitor signs canonical compact
  sorted UTF-8 JSON as {"payload":{...},"signature":"<128 hex>"}.
  Policy fields are validated by _policy. Amounts and quotas are integral
  thousandths of a credit. Quotas are remaining since a witnessed ledger
  watermark and cannot be reset by elapsed time or an expired lease.
  Use "anchor" on the trusted host to pin the opening ledger prefix, then
  independently attest balance, rates, access, feature allowance and limits.
  "status" and "preview" never reserve or dispatch calls.

GitHub Actions
  Run "issue" only on the trusted host with OILGAS_ALLOWANCE_ISSUER pointing
  to a protected signing key (Ed25519 hex or PEM). Supply the resulting
  pre-reserved permit as the workflow allowance input. Pin the verification
  key in OILGAS_ALLOWANCE_PUBLIC and supply OILGAS_ALLOWANCE_PERMIT to the
  relevant job. Bind each job to an individual permit and fresh dispatch.
  Never copy the signing key, policy or ledger to a runner. This is a spend
  check alongside the independently verified WIF identity and source policy.
"""

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from ops.limits import Budget, CAPS
from ops.session import OUT

SHA = r"[a-f0-9]{40}(?:[a-f0-9]{24})?"
NAME = r"[a-zA-Z0-9_-]{1,120}"
QUERY = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


def canonical(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(obj):
    return sha256(canonical(obj)).hexdigest()


def require(condition, reason):
    if not condition:
        raise PermissionError(reason)


def number(value, minimum=1):
    require(type(value) is int and minimum <= value < 2**63, "invalid allowance number")
    return value


def utc(value):
    t = datetime.fromisoformat(value)
    require(t.utcoffset() == timedelta(0), "require UTC timestamp")
    return t


def _now():
    return datetime.now(timezone.utc)


def _path(name):
    path = Path(os.environ.get("OILGAS_ALLOWANCE_" + name, ""))
    require(
        path.is_absolute() and path.is_file(), "missing protected allowance " + name
    )
    return path.resolve(strict=True)


def account():
    name = os.environ.get("SNOWFLAKE_ACCOUNT", "").upper()
    require(re.fullmatch(r"[A-Z0-9_.-]+", name), "missing account")
    return sha256(name.encode()).hexdigest()


def _public():
    return _path("KEY").read_text(encoding="ascii").strip()


def verify(envelope, key, kind):
    from cryptography.exceptions import InvalidSignature

    data = envelope["payload"]
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(envelope["signature"]), canonical(data)
        )
    except (ValueError, InvalidSignature) as exc:
        raise PermissionError("allowance signature") from exc
    require(
        data["kind"] == kind and data["account"] == account(), "wrong allowance scope"
    )
    return data


def _policy():
    p = verify(json.loads(_path("POLICY").read_bytes()), _public(), "trial-v1")
    now = _now()
    observed = utc(p["observed_at"])
    require(
        observed
        <= utc(p["issued_at"])
        <= now
        < utc(p["expires"])
        <= min(utc(p["trial_end"]), observed + timedelta(days=1))
        and p["date"] == observed.date().isoformat()
        and p["currency"] == "USD"
        and Decimal(p["capacity_balance"])
        == Decimal(p["on_demand_consumption_balance"])
        == 0
        and p["trial_only"] is True
        and all(re.fullmatch(QUERY, p[k]) for k in ("balance_query", "rate_query"))
        and p["balance_query"] != p["rate_query"],
        "stale or unverified free entitlement",
    )
    rates = [Decimal(s) for s in p["compute_rates"]]
    free = Decimal(p["free_usage_balance"])
    require(
        rates and all(d.is_finite() and d > 0 for d in [free, *rates]),
        "unverified rates or balance",
    )
    # The signed cap may only tighten the witnessed entitlement. Storage and
    # delayed postings must also have an explicit extra headroom allocation.
    limit = min(
        number(p["limit_milli"]),
        int(free * 1000 / max(rates)) - number(p["buffer_milli"]),
    )
    require(limit > 0 and p["features"] and p["quotas"], "insufficient headroom")
    number(p["sequence"])
    number(p["concurrent"])
    return p, limit


def anchor(db, through=None):
    """Hash the existing immutable row prefix before enabling shared execution."""
    if through is None:
        through = db.execute(
            "select coalesce(max(rowid),0) from reservations"
        ).fetchone()[0]
    rows = db.execute(
        "select rowid,operation,category,amount,recorded from reservations where rowid<=? order by rowid",
        (number(through, 0),),
    ).fetchall()
    require(len(rows) == through, "missing allowance history")
    return {"through": through, "digest": digest(rows)}


def _tables(db):
    db.execute("""create table if not exists spend_policy(
        sequence integer primary key, account text, policy text, issued real)""")
    db.execute("""create table if not exists spend_leases(
        id text primary key, operation text, feature text, binding text, policy text,
        starts real, expires real, ended real, state text, quota text, units integer,
        attempt integer, amount integer, unique(operation,attempt))""")
    db.execute("""create table if not exists spend_settlements(
        day text, observed real, proof text unique, billed integer, holds text,
        primary key(day,observed))""")
    db.execute("""create table if not exists spend_completion(
        id text primary key, envelope blob, proof text unique)""")
    db.execute("""create table if not exists spend_lifecycle(
        id text primary key, run text not null, operation text not null)""")


@contextmanager
def database(*, read=False):
    path = _path("DB")
    active = OUT / "continuation.sqlite"
    if not active.exists():
        active = OUT / "allowance.sqlite"
    require(
        not active.exists() or active.resolve() == path, "use complete active ledger"
    )
    db = sqlite3.connect(path.as_uri() + ("?mode=ro" if read else "?mode=rw"), uri=True)
    try:
        if read:
            # Preview the schema upgrade on a private snapshot. A status
            # request must not create tables or lock out a live reservation.
            snapshot = sqlite3.connect(":memory:")
            try:
                db.backup(snapshot)
                yield snapshot
            finally:
                snapshot.close()
            return
        with db:
            db.execute("begin immediate")
            yield db
    finally:
        db.close()


def _verify_db(db, p, *, persist):
    a = p["anchor"]
    require(anchor(db, a["through"]) == a, "wrong active ledger")
    require(
        db.execute(
            "select coalesce(max(observed),0) from spend_settlements"
        ).fetchone()[0]
        <= utc(p["observed_at"]).timestamp(),
        "balance older than settlement",
    )
    previous = db.execute(
        "select sequence,account,policy,issued from spend_policy order by sequence desc limit 1"
    ).fetchone()
    if previous:
        seq, acct, code, issued = previous
        require(
            acct == p["account"]
            and (
                (seq == p["sequence"] and code == digest(p))
                or (seq < p["sequence"] and issued < utc(p["issued_at"]).timestamp())
            ),
            "stale or conflicting allowance policy",
        )
        if seq == p["sequence"]:
            return
    if persist:
        db.execute(
            "insert into spend_policy values(?,?,?,?)",
            (p["sequence"], p["account"], digest(p), utc(p["issued_at"]).timestamp()),
        )


def _status(db, p, limit, now):
    # Legacy and new callers share exactly the same reservations and exposure.
    totals = Budget.tally(db)
    quotas: dict[str, int | None] = {}
    for key, cfg in p["quotas"].items():
        require(
            re.fullmatch(NAME, key)
            and re.fullmatch(QUERY, cfg["query"])
            and utc(cfg["observed_at"]) <= utc(p["issued_at"])
            and utc(cfg["observed_at"])
            < utc(cfg["expires"])
            <= utc(cfg["observed_at"]) + timedelta(days=1),
            "unknown or stale feature quota",
        )
        if now >= utc(cfg["expires"]):
            quotas[key] = None
            continue
        through = number(cfg["through"], 0)
        require(through <= p["anchor"]["through"], "quota watermark ahead of ledger")
        held = db.execute(
            """select coalesce(sum(l.units),0) from spend_leases l
               join reservations r on r.operation=l.id where l.quota=? and r.rowid>?""",
            (key, through),
        ).fetchone()[0]
        quotas[key] = number(cfg["remaining_milli"], 0) - held
    concurrent, expired = db.execute(
        """select count(case when expires>? or state in ('open','hosted','uncertain') then 1 end),
                  count(case when expires<=? then 1 end)
           from spend_leases where ended is null or state='uncertain'""",
        (now.timestamp(), now.timestamp()),
    ).fetchone()
    return dict(
        reserved_milli=totals,
        limit_milli=limit,
        remaining_milli=limit - sum(totals.values()),
        feature_remaining_milli=quotas,
        active=concurrent,
        expired_pending=expired,
        expires=p["expires"],
        policy=digest(p),
    )


def status():
    return _acquire(None, None, None, preview=True)


def _run_id(run):
    require(
        isinstance(run, str) and re.fullmatch("[a-f0-9]{64}", run),
        "invalid lifecycle run",
    )
    return run


def _stages(run):
    with database(read=True) as db:
        _tables(db)
        return db.execute(
            """select l.id,s.operation,l.attempt,l.state
            from spend_lifecycle s join spend_leases l on l.id=s.id
            where s.run=? order by l.attempt""",
            (_run_id(run),),
        ).fetchall()


def observed_leases(details, binding):
    """Verify the actual durable holds for each independently replayed portal event.

    Read a snapshot only. Expiry never counts as proof of completion. An
    uncertain timeout must first be reconciled by the independent monitor.
    """
    receipts: dict[str, str] = {}
    with database(read=True) as db:
        _tables(db)
        for d in details.values():
            trace = d["trace"]
            start, end = (
                utc(trace["started"]).timestamp(),
                utc(trace["completed"]).timestamp(),
            )
            cid = trace["correlation"]
            expected = {"portal_" + cid: "portal"}
            requests = (d["event"].get("result") or {}).get("receipts", {})
            for r in requests.values():
                if r.get("submitted") or r["type"] == "planning":
                    kind = "planning" if r["type"] == "planning" else "agent"
                    expected[digest([cid, r["request"], kind])] = kind
            ids = trace["reservations"]
            require(
                len(ids) == len(set(ids)) == len(expected)
                and not receipts.keys() & set(ids),
                "missing or reused reservations",
            )
            for key in ids:
                row = db.execute(
                    """select l.operation,l.feature,l.binding,l.policy,l.starts,l.expires,
                      l.ended,l.state,l.quota,l.units,l.attempt,l.amount,r.category,r.amount,p.account
                    from spend_leases l join reservations r on r.operation=l.id
                    join spend_policy p on p.policy=l.policy where l.id=?""",
                    (key,),
                ).fetchone()
                require(row is not None, "unrecorded lease")
                (
                    op,
                    kind,
                    source,
                    policy,
                    begun,
                    expiry,
                    stop,
                    state,
                    quota,
                    units,
                    attempt,
                    amount,
                    category,
                    reserved,
                    acct,
                ) = row
                require(
                    key == digest([account(), op, attempt])
                    and acct == account()
                    and binding == source
                    and expected.pop(op, None) == kind
                    and quota
                    and units > 0
                    and category in CAPS
                    and 0 < amount == reserved
                    and policy
                    and state in ("failed", "closed")
                    and stop
                    and start <= begun <= end <= stop
                    and end <= expiry
                    and (
                        state == "closed"
                        or trace["status"] == "TIMEOUT"
                        or (
                            trace["status"] == trace.get("decision") == "DENIED"
                            and trace["calls"] == 0
                            and not requests
                            and kind == "portal"
                        )
                    ),
                    "detached or unresolved lease",
                )
                receipts[key] = digest(row)
            require(not expected, "unreserved operation")
    return digest(receipts)


def operation_status(run):
    """Read even expired reservations to reconcile an interrupted worker."""
    return {ident: state for ident, _, _, state in _stages(run)}


def operation_attempts(run):
    return {
        operation: (attempt, state) for _, operation, attempt, state in _stages(run)
    }


def ready(binding, features=("portal", "agent", "planning")):
    """Advisory capacity on one local snapshot. No network, mutation or release.

    Sum account and shared quota exposure for a whole minimum request. Each
    real operation still requires transactional admission before dispatch.
    """
    from collections import Counter

    try:
        if not features or os.environ.get("GITHUB_ACTIONS") == "true":
            return False
        p, limit = _policy()
        now = _now()
        with database(read=True) as db:
            _tables(db)
            _verify_db(db, p, persist=False)
            state = _status(db, p, limit, now)
            if state["active"] + len(features) > p["concurrent"]:
                return False
            needed: Counter[str] = Counter()
            total = 0
            for name, n in Counter(features).items():
                _scope("ready", name, binding)
                cfg = p["features"][name]
                amount = number(cfg["milli"])
                quota = cfg["quota"]
                total += amount * n
                needed[quota] += n * number(cfg["units"])
                expiry = now + timedelta(seconds=number(cfg["seconds"]))
                if (
                    binding not in cfg["bindings"]
                    or cfg["category"] not in CAPS
                    or amount > number(p["per_call_milli"])
                    or expiry
                    > min(utc(p["expires"]), utc(p["quotas"][quota]["expires"]))
                ):
                    return False
                recent, failures = _recent(db, cfg, name, now)
                if recent + n > number(cfg["calls"]) or failures >= number(
                    cfg["failure_limit"]
                ):
                    return False
            return total <= state["remaining_milli"] and all(
                n <= (state["feature_remaining_milli"].get(q) or 0)
                for q, n in needed.items()
            )
    except (KeyError, TypeError, ValueError, ArithmeticError, OSError, sqlite3.Error):
        return False


def _recent(db, cfg, feature, now):
    return db.execute(
        """select count(*), count(case when state in ('failed','uncertain')
           or (state in ('open','hosted') and expires<=?) then 1 end)
           from spend_leases where feature=? and starts>?""",
        (now.timestamp(), feature, now.timestamp() - number(cfg["window_seconds"])),
    ).fetchone()


@dataclass(frozen=True)
class Hold:
    id: str
    expires: float
    deadline: float

    def remaining(self):
        duration = min(
            self.expires - _now().timestamp(), self.deadline - time.monotonic()
        )
        require(duration > 0, "allowance expired")
        return duration

    def check(self):
        self.remaining()


def _hold(key, expiry):
    now = _now().timestamp()
    require(expiry > now, "expired allowance")
    return Hold(key, expiry, time.monotonic() + expiry - now)


def _scope(operation, feature, binding):
    require(
        re.fullmatch(NAME, operation or "")
        and re.fullmatch(NAME, feature or "")
        and re.fullmatch(SHA, binding or ""),
        "invalid allowance scope",
    )


def _acquire(
    operation,
    feature,
    binding,
    *,
    seconds=None,
    attempt=1,
    preview=False,
    minimum=1,
    category=None,
    hosted=None,
    legacy_limit=None,
    callback=False,
):
    require(
        os.environ.get("GITHUB_ACTIONS") != "true", "hosted runner needs signed permit"
    )
    p, limit = _policy()
    lifecycle = os.environ.get("OILGAS_LIFECYCLE_RUN")
    if legacy_limit is not None:
        limit = min(limit, number(legacy_limit))
    with database(read=preview) as db:
        _tables(db)
        _verify_db(db, p, persist=not preview)
        now = _now()
        state = _status(db, p, limit, now)
        if operation is None:
            db.rollback()
            return state
        _scope(operation, feature, binding)
        cfg = p["features"].get(feature)
        require(
            cfg
            and binding in cfg["bindings"]
            and cfg["category"] in CAPS
            and (category is None or category == cfg["category"]),
            "unapproved feature or source",
        )
        amount = number(cfg["milli"])
        units = number(cfg["units"])
        quota = cfg["quota"]
        ttl = number(cfg["seconds"])
        if seconds is not None:
            require(number(seconds) <= ttl, "lease exceeds reservation")
            ttl = seconds
        expires = now + timedelta(seconds=ttl)
        require(
            number(minimum) <= amount <= number(p["per_call_milli"])
            and amount <= state["remaining_milli"]
            and state["active"] < p["concurrent"]
            and units <= (state["feature_remaining_milli"].get(quota) or 0)
            and expires <= min(utc(p["expires"]), utc(p["quotas"][quota]["expires"])),
            "insufficient spend, quota, time or concurrency allowance",
        )
        attempt = number(attempt)
        if hosted:
            operation = digest([operation, hosted])
        original = operation
        count = attempt
        if lifecycle is not None:
            require(not hosted, "hosted permits are dispatch scoped")
            operation = digest([_run_id(lifecycle), operation])
            # The worker receives a stage-wide dispatch number. After a crash
            # a later substep may be reached for the first time on dispatch 2.
            # Count actual attempts at this operation, while keeping its stable
            # dispatch number for replay rejection and completion proofs.
            maximum, count, pending = db.execute(
                """select coalesce(max(l.attempt),0),
                   count(case when l.operation=? then 1 end)+1,
                   count(case when l.attempt<? and l.state not in ('closed','failed') then 1 end)
                   from spend_lifecycle s join spend_leases l on l.id=s.id where s.run=?""",
                (operation, attempt, lifecycle),
            ).fetchone()
            require(
                maximum <= attempt <= maximum + 1 and not pending,
                "invalid lifecycle dispatch",
            )
        require(count <= 1 + number(cfg["retries"], 0), "retry cap")
        last = db.execute(
            "select attempt,state,expires,feature,binding from spend_leases where operation=? order by attempt desc limit 1",
            (operation,),
        ).fetchone()
        require(
            (not last and (attempt == 1 or lifecycle is not None))
            or (
                last
                and (
                    last[0] + 1 == attempt
                    or lifecycle is not None
                    and last[0] < attempt
                )
                and last[3:] == (feature, binding)
                and (
                    last[1] == "failed" or lifecycle is not None and last[1] == "closed"
                )
            ),
            "duplicate dispatch or invalid retry",
        )
        recent, failures = _recent(db, cfg, feature, now)
        require(
            recent < number(cfg["calls"]) and failures < number(cfg["failure_limit"]),
            "rate limit or circuit open",
        )
        if preview:
            db.rollback()
            return dict(
                state,
                feature=feature,
                reserve_milli=amount,
                quota=quota,
                units=units,
                after_milli=state["remaining_milli"] - amount,
            )
        key = digest([account(), operation, attempt])
        if lifecycle is not None:
            db.execute(
                "insert into spend_lifecycle values(?,?,?)", (key, lifecycle, original)
            )
        db.execute(
            "insert into reservations(operation,category,amount) values(?,?,?)",
            (key, cfg["category"], amount),
        )
        db.execute(
            "insert into spend_leases values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                operation,
                feature,
                binding,
                state["policy"],
                now.timestamp(),
                expires.timestamp(),
                None,
                "hosted" if hosted else "callback" if callback else "open",
                quota,
                units,
                attempt,
                amount,
            ),
        )
        return _hold(key, expires.timestamp())


def reserve(operation, feature, *, binding, **kwargs):
    """One-way reservation for callbacks which cannot signal completion."""
    return _acquire(operation, feature, binding, callback=True, **kwargs)


@contextmanager
def request_lease(feature, *, hold=None):
    """A single local request may explicitly reuse its own active reservation.

    Verify the persisted lease rather than accepting a caller-supplied amount,
    expiry or callback. The outer owner retains responsibility for closeout.
    """
    binding = os.environ.get("OILGAS_ALLOWANCE_BINDING")
    if hold is None:
        with lease(
            feature + "-" + os.urandom(16).hex(), feature, binding=binding
        ) as active:
            yield active
        return
    require(type(hold) is Hold, "existing request lease required")
    hold.check()
    p, _ = _policy()
    with database(read=True) as db:
        _verify_db(db, p, persist=False)
        row = db.execute(
            """select expires from spend_leases where id=? and feature=? and binding=?
               and policy=? and state='open' and ended is null""",
            (hold.id, feature, binding, digest(p)),
        ).fetchone()
        require(row and row[0] == hold.expires, "unrelated or closed request lease")
    yield hold
    hold.check()


def _dispatch(workflow, job, ref, owner_id, repo_id, run_number):
    require(
        re.fullmatch(r"[a-zA-Z0-9_-]+\.ya?ml", workflow)
        and re.fullmatch(NAME, job)
        and re.fullmatch(r"refs/heads/[a-zA-Z0-9_/-]+", ref)
        and all(
            re.fullmatch(r"[1-9][0-9]*", str(i))
            for i in (owner_id, repo_id, run_number)
        ),
        "invalid workflow scope",
    )
    return dict(
        workflow=workflow,
        job=job,
        ref=ref,
        owner_id=str(owner_id),
        repo_id=str(repo_id),
        run_number=str(run_number),
    )


def issue(operation, feature, *, binding, attempt=1, **github):
    dispatch = _dispatch(**github)
    raw = _path("ISSUER").read_bytes().strip()
    signer = (
        load_pem_private_key(raw, password=None)
        if raw.startswith(b"-----")
        else (Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw.decode("ascii"))))
    )
    require(
        isinstance(signer, Ed25519PrivateKey)
        and signer.public_key().public_bytes_raw().hex() == _public(),
        "wrong permit signer",
    )
    # If process or runner dies the ledger retains this hold through settlement.
    hold = _acquire(operation, feature, binding, attempt=attempt, hosted=dispatch)
    data = dict(
        kind="job-v1",
        account=account(),
        id=hold.id,
        operation=operation,
        feature=feature,
        binding=binding,
        attempt=attempt,
        dispatch=dispatch,
        expires=hold.expires,
        issued_at=_now().timestamp(),
    )
    envelope = dict(payload=data, signature=signer.sign(canonical(data)).hex())
    return base64.urlsafe_b64encode(canonical(envelope)).decode("ascii")


def _remote(operation, feature, binding, seconds, attempt):
    _scope(operation, feature, binding)
    e = os.environ
    require(
        e.get("OILGAS_ALLOWANCE_PERMIT") and e.get("OILGAS_ALLOWANCE_PUBLIC"),
        "missing hosted allowance",
    )
    data = verify(
        json.loads(
            base64.b64decode(
                e["OILGAS_ALLOWANCE_PERMIT"], altchars=b"-_", validate=True
            )
        ),
        e["OILGAS_ALLOWANCE_PUBLIC"],
        "job-v1",
    )
    d = data["dispatch"]
    ref = d["ref"]
    require(
        (operation, feature, binding, attempt)
        == (data["operation"], data["feature"], data["binding"], data["attempt"])
        and data["id"] == digest([account(), digest([operation, d]), attempt])
        and e["GITHUB_EVENT_NAME"] == "workflow_dispatch"
        and e["GITHUB_RUN_ATTEMPT"] == "1"
        and d
        == _dispatch(
            d["workflow"],
            e["GITHUB_JOB"],
            e["GITHUB_REF"],
            e["GITHUB_REPOSITORY_OWNER_ID"],
            e["GITHUB_REPOSITORY_ID"],
            e["GITHUB_RUN_NUMBER"],
        )
        and e["GITHUB_SHA"] == binding
        and e["GITHUB_WORKFLOW_REF"]
        == e["GITHUB_REPOSITORY"] + "/.github/workflows/" + d["workflow"] + "@" + ref
        and data["issued_at"] <= _now().timestamp(),
        "allowance dispatch mismatch",
    )
    hold = _hold(data["id"], data["expires"])
    if seconds is not None:
        require(number(seconds) <= hold.remaining(), "insufficient job window")
    # GitHub pins run_number, workflow and attempt. Prevent accidental reuse
    # across multiple steps/processes in this particular job as well.
    marker = Path(e["RUNNER_TEMP"]) / ("oilgas-spend-" + hold.id)
    with marker.open("xb"):
        pass
    return hold


@contextmanager
def lease(
    operation, feature, *, binding, seconds=None, attempt=1, minimum=1, category=None
):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        require(
            minimum == 1 and category is None,
            "hosted permit does not bind a local minimum",
        )
        hold = _remote(operation, feature, binding, seconds, attempt)
        yield hold
        hold.check()
        return
    hold = _acquire(
        operation,
        feature,
        binding,
        seconds=seconds,
        attempt=attempt,
        minimum=minimum,
        category=category,
    )
    result = "failed"
    try:
        hold.check()
        yield hold
        hold.check()
        result = "closed"
    except (TimeoutError, subprocess.TimeoutExpired, ConnectionError):
        result = "uncertain"
        raise
    finally:
        if result != "closed" and (
            _now().timestamp() >= hold.expires or time.monotonic() >= hold.deadline
        ):
            result = "uncertain"
        with database() as db:
            changed = db.execute(
                "update spend_leases set state=?,ended=? where id=? and ended is null",
                (result, _now().timestamp(), hold.id),
            )
            require(changed.rowcount == 1, "lost allowance lease")


def complete(envelope):
    """Persist independent proof of a completed hosted or interrupted job.

    The trusted monitor verifies the final workflow/job state and query
    history. An expired dispatch alone never evidences that work drained.
    Completion does not reduce account or service exposure.
    """
    data = verify(envelope, _public(), "completion-v1")
    operation = data["operation"]
    dispatch = data.get("dispatch")
    _scope(operation, data["feature"], data["binding"])
    if dispatch:
        require(
            _dispatch(**dispatch) == dispatch
            and number(data["run_id"]) > 0
            and data["run_attempt"] == 1,
            "unverified hosted run",
        )
        operation = digest([operation, dispatch])
    elif data.get("lifecycle") is not None:
        operation = digest([_run_id(data["lifecycle"]), operation])
    ident = digest([account(), operation, number(data["attempt"])])
    end = utc(data["finished"])
    require(
        data["id"] == ident
        and data["drained"] is True
        and data["result"] in {"success", "failure", "cancelled"}
        and end <= utc(data["observed_at"]) <= _now()
        and re.fullmatch(QUERY, data["history_query"])
        and re.fullmatch("[0-9a-f]{64}", data["evidence"]),
        "unknown completion",
    )
    with database() as db:
        _tables(db)
        prior = db.execute(
            "select proof from spend_completion where id=?", (ident,)
        ).fetchone()
        if prior:
            require(prior == (digest(envelope),), "conflicting completion")
            return ident
        row = db.execute(
            "select starts,expires,state from spend_leases where id=? and feature=? and binding=? and policy=?",
            (ident, data["feature"], data["binding"], data["policy"]),
        ).fetchone()
        require(
            row
            and row[0] <= end.timestamp()
            and (
                row[2] == "hosted"
                if dispatch
                else row[2] in {"callback", "uncertain"}
                or (row[2] == "open" and row[1] <= _now().timestamp())
            ),
            "completion scope",
        )
        db.execute(
            "insert into spend_completion values(?,?,?)",
            (ident, canonical(envelope), digest(envelope)),
        )
        db.execute(
            "update spend_leases set state=?,ended=? where id=?",
            (
                "closed" if data["result"] == "success" else "failed",
                end.timestamp(),
                ident,
            ),
        )
    return ident


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    subs = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "run", "issue", "status", "anchor", "settle", "complete"):
        sub = subs.add_parser(action)
        if action in ("status", "anchor"):
            continue
        if action in {"settle", "complete"}:
            sub.add_argument("receipt", type=Path)
            continue
        for name in ("operation", "feature", "binding"):
            sub.add_argument("--" + name, required=True)
        sub.add_argument("--attempt", type=int, default=1)
        if action == "issue":
            for name in ("workflow", "job", "ref", "owner-id", "repo-id", "run-number"):
                sub.add_argument("--" + name, required=True)
        if action == "run":
            sub.add_argument("command", nargs=argparse.REMAINDER)
    data = vars(parser.parse_args())
    action = data.pop("action")
    if action == "run":
        command = data.pop("command")
        require(
            command[:1] == ["--"]
            and len(command) >= 2
            and os.environ.get("GITHUB_ACTIONS") != "true",
            "local command required after --",
        )
        with lease(**data) as hold:
            env = {
                k: v for k, v in os.environ.items() if k != "OILGAS_ALLOWANCE_ISSUER"
            }
            env["OILGAS_ALLOWANCE_BINDING"] = data["binding"]
            subprocess.run(command[1:], check=True, timeout=hold.remaining(), env=env)
    elif action == "issue":
        print(issue(**data))
    elif action == "anchor":
        with database(read=True) as db:
            print(json.dumps(anchor(db)))
    elif action == "complete":
        print(complete(json.loads(data["receipt"].read_bytes())))
    elif action == "settle":
        from ops.settlement import settle

        print(json.dumps(settle(json.loads(data["receipt"].read_bytes()))))
    else:
        print(
            json.dumps(
                status() if action == "status" else _acquire(**data, preview=True)
            )
        )


if __name__ == "__main__":
    main()
