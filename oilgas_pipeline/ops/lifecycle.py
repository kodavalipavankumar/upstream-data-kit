"""Trusted dispatch consumer. No branch source, tokens or permissions from job input.

Run with --check or let each isolated worker consume the next signed assignment.
A signed deployment reference proves provenance only. The database remains the
sole route authority. Aborted and timed-out commands require journal recovery.
"""

import argparse
from contextlib import contextmanager
import sqlite3
import time
import json
from datetime import datetime, timezone
import os
import re
import subprocess
import sys
from uuid import uuid4

import requests
from ai.control_plane.inventory import _sign
from ai.control_plane.qualification import check
from ai.control_plane.trust import builds, HEX, read, signed, ROOT
from ai.release.snapshot import digest
from ops.allowance import status
from ops.protected import private
from ai.control_plane.trust import atomic, decode

# Isolated executors have exactly one key. The owner cannot create the validator's receipts.
STAGES = {
    "delivery": ("owner", "ops.delivery"),
    "custody": ("owner", "ops.custody"),
    "connector": ("owner", "ai.mcp.transport"),
    "access": ("owner", "ops.custody"),
    "verify-access": ("owner", "ops.custody"),
    "prepare": ("owner", "ai.control_plane.inventory"),
    "observe": ("validator", "ai.control_plane.inventory"),
    "seal": ("owner", "ai.control_plane.inventory"),
    "validation-privileges": ("owner", "ops.freshness"),
    "validation-observe": ("validator", "ops.freshness"),
    "isolation": ("validator", "ops.isolation"),
    "primary": ("validator", "ops.protected"),
    "score": ("validator", "ops.protected"),
    "blind-freeze": ("custodian", "ops.blind"),
    "blind-run": ("custodian", "ops.blind"),
    "blind-observe": ("validator", "ops.blind"),
    "blind-score": ("custodian", "ops.blind"),
    "blind": ("validator", "ops.qualification"),
    "collect": ("validator", "ops.qualification"),
    "attest": ("validator", "ops.protected"),
    "begin": ("promoter", "ops.release_action"),
    "validation-smoke": ("validator", "ops.protected"),
    "validation-score": ("validator", "ops.protected"),
    "record": ("validator", "ops.release_action"),
    "commit": ("promoter", "ops.release_action"),
    "broker": ("owner", "ops.custody"),
    "verify-broker": ("owner", "ops.custody"),
    "canary-privileges": ("owner", "ops.freshness"),
    "canary-observe": ("validator", "ops.freshness"),
    "consumer-smoke": ("consumer", "ops.protected"),
    "consumer-score": ("validator", "ops.protected"),
    "record-canary": ("validator", "ops.release_action"),
    "confirm": ("promoter", "ops.release_action"),
    "active-privileges": ("owner", "ops.freshness"),
    "active-observe": ("validator", "ops.freshness"),
    "active-smoke": ("consumer", "ops.protected"),
    "active-score": ("validator", "ops.protected"),
    "record-active": ("validator", "ops.release_action"),
    "verify": ("promoter", "ops.release_action"),
    "cleanup": ("owner", "ops.custody"),
}

STAGES["select"] = STAGES["renew"] = ("owner", "ai.control_plane.inventory")


def authorized_build(repo, sha, run_id, token, *, get=requests.get):
    """Historical run summary only. Live delivery requires ops.delivery.verify_run."""
    check(
        re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
        and re.fullmatch("[a-f0-9]{40}", sha)
        and re.fullmatch("[1-9][0-9]*", str(run_id)),
        "invalid delivery request",
    )
    url = "https://api.github.com/repos/" + repo

    def fetch(path):
        response = get(
            url + path,
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/vnd.github+json",
            },
            timeout=(5, 15),
            allow_redirects=False,
        )
        check(response.status_code == 200, "private delivery lookup")
        return response.json()

    info = fetch("")
    check(info["private"] is True and info["full_name"] == repo, "repository")
    run = fetch("/actions/runs/" + str(run_id))
    check(
        run["head_sha"] == sha
        and run["head_branch"] == "lab-production"
        and run["path"] == ".github/workflows/production.yml"
        and run["run_attempt"] == 1
        and run["event"] == "workflow_dispatch"
        and run["conclusion"] == "success"
        and run["repository"]["id"] == info["id"] == run["head_repository"]["id"],
        "workflow delivery",
    )
    jobs = fetch("/actions/runs/" + str(run_id) + "/jobs")
    check(
        jobs["total_count"] == 2
        and {j["name"]: j["conclusion"] for j in jobs["jobs"]}
        == {"candidate": "success", "control-handoff": "success"},
        "incomplete deployment",
    )
    return dict(repo=info["id"], owner=info["owner"]["id"], sha=sha, id=str(run_id))


def chain(action):
    check(action in {"promote", "rollback", "renew"}, "action")
    steps = [s for s in STAGES if s not in {"select", "renew"}]
    if action == "renew":
        return ["renew"] + steps[
            steps.index("validation-privileges") : steps.index("begin")
        ]
    if action == "rollback":
        return [
            "select",
            "begin",
            "validation-privileges",
            "validation-observe",
        ] + steps[steps.index("validation-smoke") :]
    return steps


def validate(plan, keys, mode):
    check(
        len(set(keys.values())) == 5
        and set(keys) == {"owner", "validator", "custodian", "promoter", "consumer"}
        and all(re.fullmatch(HEX, v) for v in keys.values()),
        "actor separation",
    )
    check(
        re.fullmatch("[a-zA-Z0-9_-]{1,64}", plan["operation"])
        and plan["action"] == mode
        and re.fullmatch("R[0-9]{4,10}", plan["release"])
        and int(plan["release"][1:]) > 8
        and re.fullmatch("[a-f0-9]{40}", plan["sha"])
        and plan["roots"] == digest(keys)
        and plan["components"] == builds()
        and type(plan["timeout_seconds"]) is int
        and plan["timeout_seconds"] > 0,
        "unreviewed command or build",
    )
    prior = plan["prior"]
    if prior is not None:
        check(
            set(prior) == {"release", "digest"}
            and prior["release"] != plan["release"]
            and re.fullmatch("R[0-9]{4,10}", prior["release"])
            and int(prior["release"][1:]) > 8
            and re.fullmatch(HEX, prior["digest"]),
            "previous target",
        )
    if mode == "renew":
        check(
            prior is None
            and re.fullmatch(HEX, plan["previous_evidence"])
            and re.fullmatch(HEX, plan["target"]),
            "invalid renewal",
        )
    elif mode == "rollback":
        check(prior and re.fullmatch(HEX, plan["target"]), "rollback identity")
    else:
        check(plan["target"] is None, "promotion seal derived from readback")
    check(
        set(plan["evidence"])
        == {
            "source",
            "native_git",
            "ci",
            "development",
            "comparison",
            "review",
            "artifact",
            "entitlement",
        }
        and all(re.fullmatch(HEX, v) for v in plan["evidence"].values()),
        "prerequisites",
    )
    return chain(mode)


def roots():
    return {
        k: os.environ["OILGAS_" + k.upper() + "_PUBLIC"]
        for k in ("owner", "validator", "custodian", "promoter", "consumer")
    }


def load(mode, *, recovery=False):
    keys = roots()
    envelope = read(private("CAMPAIGN"))
    account = os.environ["OILGAS_LOCATOR"]
    issued = datetime.fromisoformat(envelope["body"]["issued"])
    check(issued <= datetime.now(timezone.utc), "future dispatch")
    plan = signed(
        envelope, keys["owner"], "deployment", account, now=issued if recovery else None
    )
    steps = validate(plan, keys, mode)
    check(plan.get("protocol") == "deployment/2", "obsolete deployment")
    from ai.release.package import checkout

    checkout(plan["sha"])
    folder = private("JOURNAL") / plan["operation"]
    folder.mkdir(mode=0o700, exist_ok=True)
    check(
        not folder.is_symlink()
        and folder.resolve().parent == private("JOURNAL").resolve(),
        "journal path",
    )
    if not recovery and mode in {"rollback", "renew"}:
        retained(plan, keys, account, mode)
    return envelope, account, plan, steps, keys, folder


def retained(plan, keys, account, mode):
    """Retain the exact original delivery chain, including across dispatch expiry."""
    origin = plan["origin"]
    check(
        re.fullmatch("[a-zA-Z0-9_-]{1,64}", origin) and origin != plan["operation"],
        "prior dispatch",
    )
    directory = private("JOURNAL") / origin
    check(not directory.is_symlink(), "prior directory")
    envelope = read(directory / "dispatch.json")
    original = signed(
        envelope,
        keys["owner"],
        "deployment",
        account,
        now=datetime.fromisoformat(envelope["body"]["issued"]),
    )
    check(
        original["protocol"] == "deployment/2"
        and original["operation"] == origin
        and all(
            plan[k] == original[k]
            for k in ("delivery", "components", "roots", "release", "sha")
        )
        and plan["evidence"]
        == dict(original["evidence"], entitlement=plan["evidence"]["entitlement"]),
        "changed retained delivery",
    )
    previous = (
        envelope,
        account,
        original,
        validate(original, keys, "promote"),
        keys,
        directory,
    )
    name, _, seal = pending(previous, recovery=True)
    check(
        seal == plan["target"]
        and (name is None or mode == "renew" and (directory / "attest.json").exists()),
        "unverified prior dispatch",
    )


def pending(data, *, recovery=False):
    envelope, account, plan, steps, keys, folder = data
    link = digest(envelope)
    issued = datetime.fromisoformat(envelope["body"]["issued"])
    expiry = datetime.fromisoformat(envelope["body"]["expires"])
    target = plan["target"]
    for index, name in enumerate(steps):
        proof = folder / (name + ".json")
        if not proof.exists():
            check(
                not any(
                    (folder / (later + ".json")).exists()
                    for later in steps[index + 1 :]
                ),
                "out of order receipts",
            )
            return name, link, target
        actor = STAGES[name][0]
        envelope = read(proof)
        ts = datetime.fromisoformat(envelope["body"]["issued"])
        receipt = signed(
            envelope, keys[actor], "stage", account, now=ts if recovery else None
        )
        check(
            issued <= ts <= datetime.now(timezone.utc) and ts < expiry,
            "stage chronology",
        )
        issued = ts
        if plan.get("protocol") == "deployment/2" or "attempt" in receipt:
            check(
                datetime.fromisoformat(envelope["body"]["expires"]) == expiry
                and receipt["dispatch"] == digest(data[0])
                and receipt["components"] == digest(plan["components"]),
                "wrong dispatch",
            )
            starts = attempts(data, name, link)
            check(
                starts
                and receipt["attempt"] == len(starts)
                and receipt["started"] == digest(starts[-1]),
                "stage receipt binding",
            )
        check(
            receipt["previous"] == link
            and receipt["name"] == name
            and receipt["operation"] == plan["operation"]
            and receipt["actor"] == actor
            and receipt["result"] == "completed"
            and re.fullmatch(HEX, receipt["evidence"]),
            "stage substitution",
        )
        if name == "seal":
            target = receipt["target"]
            check(re.fullmatch(HEX, target), "unsealed candidate")
        check(receipt["target"] == target, "inventory changed")
        link = digest(envelope)
    return None, link, target


def fixed_args(plan, name, target):
    op = plan["operation"]
    module = STAGES[name][1]
    if module == "ops.delivery":
        return ["verify"]
    if module == "ops.isolation":
        return [target]
    if module == "ops.blind":
        return [name.removeprefix("blind-"), target]
    if module == "ai.mcp.transport":
        return ["deploy", "PROD", plan["release"]]
    if module in {"ai.control_plane.inventory", "ops.custody", "ops.freshness"}:
        paths = [str(private("BUNDLE")), str(private("DBT_MANIFEST"))]
        if module == "ops.custody":
            if name == "cleanup":
                return paths + ["reconcile"]
            return paths + [
                "transfer"
                if name == "custody"
                else "check"
                if name.startswith("verify-")
                else "authorize",
                "--role",
                "OILGAS_PROD_CONSUMER" if "broker" in name else "OILGAS_VALIDATOR",
            ]
        if module == "ops.freshness":
            lane, step = name.split("-")
            return [step, target, *paths, "--lane", lane] + (
                ["--operation", op] if lane == "canary" else []
            )
        if name in {"renew", "select"}:
            return paths + [
                name,
                "--config",
                str(private("OWNER_CONFIG")),
                "--target",
                target,
            ]
        args = paths + [name, "--proposal", str(private("PROPOSAL"))]
        if name != "prepare":
            args += ["--observation", str(private("OBSERVATION"))]
        if name != "observe":
            args += ["--config", str(private("OWNER_CONFIG"))]
        else:
            args += ["--local", str(private("REFERENCE_DB"))]
        return args
    if name in {"primary", "score", "attest", "blind", "collect"}:
        return ["run" if name == "primary" else name, target]
    if name.endswith(("-smoke", "-score")):
        lane = name.split("-")[0].replace("consumer", "canary")
        return [
            "run" if name.endswith("smoke") else "score",
            target,
            "--suite",
            "smoke",
            "--lane",
            lane,
            "--operation",
            op,
            "--port",
            {"validation": "8081", "canary": "8082", "active": "8080"}[lane],
        ]
    return [name, plan["action"]]


def signer(actor, keys):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    check(
        actor in keys
        and all(
            not os.environ.get("OILGAS_" + k.upper() + "_SIGNING_FILE")
            for k in keys
            if k != actor
        ),
        "worker separation",
    )
    key = Ed25519PrivateKey.from_private_bytes(
        private(actor.upper() + "_SIGNING_FILE").read_bytes()
    )
    check(key.public_key().public_bytes_raw().hex() == keys[actor], "wrong worker key")
    return key


@contextmanager
def locked(folder):
    """One host, one filesystem, advisory SQLite write lock released on process death."""
    path = folder / "lock.db"
    check(not path.is_symlink(), "journal lock")
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        db.execute("begin immediate")
        yield
    finally:
        db.close()


def attempts(data, name, link):
    envelope, account, plan, steps, keys, folder = data
    actor = (
        "promoter"
        if name == "recover"
        else "owner"
        if name == "withdraw"
        else STAGES[name][0]
    )
    rows: list[dict] = []
    for number, path in enumerate(sorted(folder.glob(name + ".*.start")), 1):
        check(path.name == f"{name}.{number:08d}.start", "attempt sequence")
        entry = read(path)
        when = datetime.fromisoformat(entry["body"]["issued"])
        row = signed(entry, keys[actor], "stage-start", account, now=when)
        check(
            row["dispatch"] == digest(envelope)
            and row["previous"] == link
            and row["stage"] == name
            and row["attempt"] == number
            and row["actor"] == actor
            and row["components"] == digest(plan["components"])
            and row["parent"] == (digest(rows[-1]) if rows else None)
            and when <= datetime.now(timezone.utc),
            "foreign attempt",
        )
        rows.append(entry)
    return rows


def stage_state(data):
    folder = data[-1]
    name, link, target = pending(data, recovery=True)
    if (folder / "terminal.json").exists():
        entry = read(folder / "terminal.json")
        state = signed(
            entry,
            data[4]["promoter"],
            "recovery",
            data[1],
            now=datetime.fromisoformat(entry["body"]["issued"]),
        )
        check(
            state["dispatch"] == digest(data[0])
            and state["target"] == target
            and state["previous"] == link,
            "competing terminal decision",
        )
        return "aborted", name, link, target
    if not name:
        return "completed", None, link, target
    rows = attempts(data, name, link)
    if datetime.fromisoformat(data[0]["body"]["expires"]) <= datetime.now(timezone.utc):
        return "expired", name, link, target
    if not rows:
        return "pending", name, link, target
    end = folder / f"{name}.{len(rows):08d}.failed"
    if end.exists():
        entry = read(end)
        result = signed(
            entry,
            data[4][STAGES[name][0]],
            "stage-failure",
            data[1],
            now=datetime.fromisoformat(entry["body"]["issued"]),
        )
        check(result["started"] == digest(rows[-1]), "failure substitution")
        return "failed", name, link, target
    return "interrupted", name, link, target


def wait_ready(port, timeout):
    """Wait for a cold loopback worker. Never send a prompt as a probe."""
    deadline = time.monotonic() + timeout
    with requests.Session() as client:
        client.trust_env = False
        while time.monotonic() < deadline:
            try:
                response = client.get(
                    f"http://127.0.0.1:{port}/ready",
                    timeout=(2, 8),
                    allow_redirects=False,
                )
                if response.status_code == 200 and response.json() == {
                    "status": "ready"
                }:
                    return
            except requests.RequestException:
                pass
            time.sleep(1)
    raise TimeoutError("worker not ready")


def run_stage(data, name, link, target, attempt):
    envelope, account, plan, _, keys, folder = data
    module = STAGES[name][1]
    if name in {"select", "seal", "renew"}:
        installed = private("BUILDS") / plan["sha"] / "oilgas_pipeline"
        check(
            installed.resolve(strict=True) == installed
            and builds(installed) == plan["components"],
            "installed component drift",
        )
    if module in {"ai.control_plane.inventory", "ops.custody"}:
        from ai.release.verify import verify

        manifest, graph, _ = verify(private("BUNDLE"), private("DBT_MANIFEST"))
        check(
            manifest["commit"] == plan["sha"]
            and manifest["release"] == plan["release"]
            and graph["environment"] == "PROD"
            and digest(manifest) == plan["evidence"]["artifact"]
            and graph["review_digest"] == plan["evidence"]["review"]
            and graph["config"]["source_snapshot"] == plan["evidence"]["source"],
            "wrong delivered artifact",
        )
    args = fixed_args(plan, name, target)
    expires = datetime.fromisoformat(envelope["body"]["expires"])
    deadline = min(expires.timestamp(), time.time() + plan["timeout_seconds"])
    if module in {"ops.protected", "ops.blind"} and args[0] == "run":
        wait_ready(
            args[args.index("--port") + 1] if "--port" in args else 8081,
            deadline - time.time(),
        )
    environment = dict(
        os.environ, OILGAS_LIFECYCLE_RUN=digest([digest(envelope), name])
    )
    if module == "ops.protected" and name.endswith(("-smoke", "-score")):
        lane = name.split("-")[0].replace("consumer", "canary")
        environment["OILGAS_REFERENCE_LABELS"] = str(private(lane.upper() + "_LABELS"))
        if name.endswith("-smoke"):
            for key in (
                "CALLER_TOKEN_FILE",
                "RESTRICTED_TOKEN_FILE",
                "DOCS_TOKEN_FILE",
            ):
                binding = "OILGAS_" + lane.upper() + "_" + key
                if binding in environment:
                    environment["OILGAS_" + key] = environment[binding]
    if module == "ops.freshness":
        lane = name.split("-")[0]
        base = private("MONITOR_DIR")
        environment["OILGAS_FRESHNESS"] = str(base / (lane + "-freshness.json"))
        environment["OILGAS_GRANT_OBSERVATION"] = str(base / (lane + "-grants.json"))
    if module not in {"ops.qualification", "ops.delivery"}:
        args += ["--attempt", str(attempt)]
    remaining = deadline - time.time()
    check(remaining > 0, "expired stage")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", module, *args],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        timeout=remaining,
        check=False,
    )
    check(proc.returncode == 0, "stage failed, reconcile protected journal")
    if name == "seal":
        target = decode(proc.stdout.strip().splitlines()[-1])["seal"]
        check(re.fullmatch(HEX, target), "seal missing")
    score_path = {
        "score": "PRIMARY_PROOFS",
        "validation-score": "PRE_SMOKE",
        "consumer-score": "POST_SMOKE",
        "active-score": "ACTIVE_SMOKE",
        "collect": "QUALIFICATION",
    }.get(name)
    observed = None
    if score_path:
        observed = digest(read(private(score_path)))
        check(observed.encode() in proc.stdout, "score substitution")
    return dict(
        target=target,
        scores=observed,
        evidence=digest([module, proc.stdout.hex(), proc.returncode]),
    )


def lease_attempt(run_id):
    from ops.allowance import operation_attempts

    latest = operation_attempts(run_id)
    check(
        all(state in {"closed", "failed"} for n, state in latest.values()),
        "pending server execution, reconcile ledger",
    )
    return max((n for n, state in latest.values()), default=0) + 1


def execute(data, name, link, target, actor, *, resume=False):
    envelope, account, plan, steps, keys, folder = data
    check(STAGES[name][0] == actor, "wrong worker")
    key = signer(actor, keys)
    state, current, previous, expected = stage_state(data)
    check(
        (name, link, target) == (current, previous, expected)
        and (state == "pending" or resume and state in {"failed", "interrupted"}),
        "unexpected continuation",
    )
    expiry = envelope["body"]["expires"]
    rows = attempts(data, name, link)
    number = len(rows) + 1
    allowance = status()
    execution = digest([digest(envelope), name])
    attempt = lease_attempt(execution)
    started = dict(
        dispatch=digest(envelope),
        previous=link,
        stage=name,
        actor=actor,
        attempt=number,
        components=digest(plan["components"]),
        permit=allowance["policy"],
        execution=execution,
        lease_attempt=attempt,
        parent=digest(rows[-1]) if rows else None,
        id=uuid4().hex,
    )
    marker = _sign(key, "stage-start", account, expiry, started)
    atomic(folder / f"{name}.{number:08d}.start", marker)
    try:
        from ops.allowance import operation_status

        result = run_stage(data, name, link, target, attempt)
        leases = operation_status(execution)
        check(
            all(state in {"closed", "failed"} for state in leases.values()),
            "undrained execution",
        )
        receipt = dict(
            previous=link,
            name=name,
            operation=plan["operation"],
            actor=actor,
            result="completed",
            leases=leases,
            **result,
            started=digest(marker),
            attempt=number,
            dispatch=digest(envelope),
            components=digest(plan["components"]),
        )
        atomic(folder / (name + ".json"), _sign(key, "stage", account, expiry, receipt))
    except BaseException as exc:
        if datetime.now(timezone.utc) < datetime.fromisoformat(expiry):
            failure = _sign(
                key,
                "stage-failure",
                account,
                expiry,
                dict(started=digest(marker), error=type(exc).__name__),
            )
            atomic(folder / f"{name}.{number:08d}.failed", failure)
        raise


@contextmanager
def recovery_scope(execution):
    previous = os.environ.get("OILGAS_LIFECYCLE_RUN")
    os.environ["OILGAS_LIFECYCLE_RUN"] = execution
    try:
        yield lease_attempt(execution)
    finally:
        if previous is None:
            os.environ.pop("OILGAS_LIFECYCLE_RUN", None)
        else:
            os.environ["OILGAS_LIFECYCLE_RUN"] = previous


def recover(data, link, target):
    """Only a promoter can abort an uncommitted transition or quarantine an unverified switch."""
    from ops.release_action import apply, promoter
    from datetime import timedelta

    envelope, account, plan, _, keys, folder = data
    key = signer("promoter", keys)
    check(target and plan["action"] != "renew", "no transition to recover")
    previous = attempts(data, "recover", link)
    number = len(previous) + 1
    expiry = (
        datetime.now(timezone.utc) + timedelta(seconds=plan["timeout_seconds"])
    ).isoformat()
    row = dict(
        dispatch=digest(envelope),
        previous=link,
        stage="recover",
        actor="promoter",
        attempt=number,
        components=digest(plan["components"]),
        permit=status()["policy"],
        parent=digest(previous[-1]) if previous else None,
    )
    atomic(
        folder / f"recover.{number:08d}.start",
        _sign(key, "stage-start", account, expiry, row),
    )
    with (
        recovery_scope(digest([digest(envelope), "recover"])) as attempt,
        promoter(plan, "recover", attempt) as run,
    ):
        route = apply(run, "recover", plan, target)
        check(
            route
            in {"NOT_STARTED", "VERIFY_PRIOR_OR_QUARANTINE", "QUARANTINED", "VERIFIED"},
            "recovery incomplete",
        )
        receipt = dict(
            dispatch=digest(envelope),
            target=target,
            previous=link,
            route=route,
            query=run.cur.sfqid,
        )
    if route == "VERIFIED":
        # A lost final reply may already be durable. Replay the read-only VERIFY readback and cleanup.
        return route
    atomic(folder / "terminal.json", _sign(key, "recovery", account, expiry, receipt))
    return route


def withdraw(data, target):
    """Owner removes only the broker grants on the independently quarantined graph."""
    from datetime import timedelta
    from ai.release.verify import verify

    envelope, account, plan, _, keys, folder = data
    terminal = read(folder / "terminal.json")
    authority = signed(
        terminal,
        keys["promoter"],
        "recovery",
        account,
        now=datetime.fromisoformat(terminal["body"]["issued"]),
    )
    check(
        authority["dispatch"] == digest(envelope) and authority["target"] == target,
        "unrelated recovery",
    )
    if authority["route"] != "QUARANTINED":
        return
    path = folder / "withdraw.json"
    link = digest(terminal)
    if path.exists():
        entry = read(path)
        receipt = signed(
            entry,
            keys["owner"],
            "withdrawal",
            account,
            now=datetime.fromisoformat(entry["body"]["issued"]),
        )
        check(
            receipt["terminal"] == link and receipt["target"] == target,
            "withdrawal substitution",
        )
        return
    key = signer("owner", keys)
    bundle, dbt = private("BUNDLE"), private("DBT_MANIFEST")
    manifest, graph, _ = verify(bundle, dbt)
    check(
        digest(manifest) == plan["evidence"]["artifact"]
        and manifest["commit"] == plan["sha"]
        and manifest["release"] == plan["release"]
        and graph["environment"] == "PROD",
        "quarantine graph",
    )
    previous = attempts(data, "withdraw", link)
    number = len(previous) + 1
    invocation = digest([digest(envelope), "withdraw"])
    attempt = lease_attempt(invocation)
    limit = (
        datetime.now(timezone.utc) + timedelta(seconds=plan["timeout_seconds"])
    ).isoformat()
    started = dict(
        dispatch=digest(envelope),
        previous=link,
        stage="withdraw",
        actor="owner",
        attempt=number,
        lease_attempt=attempt,
        components=digest(plan["components"]),
        permit=status()["policy"],
        parent=digest(previous[-1]) if previous else None,
    )
    atomic(
        folder / f"withdraw.{number:08d}.start",
        _sign(key, "stage-start", account, limit, started),
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "ops.custody",
            str(bundle),
            str(dbt),
            "withdraw",
            "--attempt",
            str(attempt),
        ],
        cwd=ROOT,
        env=dict(os.environ, OILGAS_LIFECYCLE_RUN=invocation),
        capture_output=True,
        timeout=plan["timeout_seconds"],
        check=False,
    )
    check(result.returncode == 0, "broker withdrawal incomplete")
    atomic(
        path,
        _sign(
            key,
            "withdrawal",
            account,
            limit,
            dict(terminal=link, target=target, result=digest(result.stdout.hex())),
        ),
    )


def tick(data, actor, *, resume=False, abort=False, check_only=False):
    envelope, account, plan, steps, keys, folder = data
    with locked(folder):
        if not check_only:
            dispatch = folder / "dispatch.json"
            if not dispatch.exists():
                atomic(dispatch, envelope)
            check(read(dispatch) == envelope, "operation ID already bound")
        state, name, link, target = stage_state(data)
        print(state, name or "-", STAGES[name][0] if name else "-", flush=True)
        if state == "aborted" and actor == "owner" and not check_only:
            withdraw(data, target)
        if check_only or state in {"completed", "aborted"}:
            return "stop"
        cutover = "begin" in steps and steps.index("begin") <= steps.index(
            name
        ) <= steps.index("verify")
        if abort or (
            cutover
            and actor == "promoter"
            and state in {"failed", "expired", "interrupted"}
            and not resume
        ):
            check(actor == "promoter", "promoter recovery")
            result = recover(data, link, target)
            print("reconciled", result)
            return "stop"
        if state == "expired":
            if actor == "owner" and cutover:
                return "wait"
            raise PermissionError("dispatch expired")
        if actor != STAGES[name][0]:
            return "wait"
        if state != "pending" and not resume:
            return "wait"
        execute(data, name, link, target, actor, resume=resume)
        return "continue"


def checklist(action="promote"):
    """JSON-safe stage inventory, never a qualification result."""
    result: list[dict] = []
    for name in chain(action):
        actor, module = STAGES[name]
        run = f"python -m ops.lifecycle {action}"
        budget = "validation"
        if name in {"blind", "collect", "delivery", "blind-freeze", "blind-score"}:
            budget = "offline"
        elif name in {"primary", "blind-run"} or name.endswith("-smoke"):
            budget = "portal"
        elif name == "connector":
            budget = "candidate"
        result.append(
            dict(
                stage=name,
                actor=actor,
                prerequisites=[result[-1]["stage"]]
                if result
                else ["signed dispatch", "pinned build", "verified trial policy"],
                command=run + " --watch",
                module=module,
                budget=budget,
                artifact=name + ".json",
                success="completed signed receipt, exact predecessor and readback",
                failure="signed failure or unclosed start",
                recovery=run
                + " --resume after server reconciliation, promoter --abort for unsafe transitions",
                status="REQUIRES_EVIDENCE",
            )
        )
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["promote", "rollback", "renew"])
    mode = p.add_mutually_exclusive_group()
    for flag in ("check", "watch", "resume", "abort", "checklist"):
        mode.add_argument("--" + flag, action="store_true")
    args = p.parse_args()
    if args.checklist:
        print(json.dumps(checklist(args.action), indent=2))
        return
    actor = os.environ.get("OILGAS_ACTOR")
    data = load(args.action, recovery=True)
    if not args.abort and datetime.fromisoformat(
        data[0]["body"]["expires"]
    ) > datetime.now(timezone.utc):
        if args.action != "promote":
            retained(data[2], data[4], data[1], args.action)
        check(
            data[2]["evidence"]["entitlement"] == status()["policy"],
            "changed trial policy",
        )
    if not args.check:
        check(actor in data[4], "worker identity")
    while True:
        try:
            outcome = tick(
                data, actor, resume=args.resume, abort=args.abort, check_only=args.check
            )
        except sqlite3.OperationalError as exc:
            if (
                not args.watch
                or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
            ):
                raise
            outcome = "wait"
        except Exception:
            if actor == "owner" and args.watch:
                state, name, _, _ = stage_state(data)
                if state == "failed" and name in {
                    "broker",
                    "verify-broker",
                    "canary-privileges",
                    "active-privileges",
                }:
                    time.sleep(5)
                    continue
            # A failed promoter action may itself have committed. Recover via server history.
            if actor == "promoter" and not (args.check or args.abort):
                with locked(data[-1]):
                    state, name, link, target = stage_state(data)
                    if (
                        target
                        and name in {"begin", "commit", "confirm", "verify"}
                        and state in {"failed", "expired", "interrupted"}
                    ):
                        recover(data, link, target)
            raise
        if outcome == "stop" or outcome == "wait" and not args.watch:
            return
        if outcome == "wait":
            time.sleep(5)


if __name__ == "__main__":
    main()
