"""Trusted dispatch consumer. No branch source, tokens or permissions from job input.

Run with --check or let each isolated worker consume the next signed assignment.
A signed deployment reference proves provenance only. The database remains the
sole route authority. Aborted and timed-out commands require journal recovery.
"""

import argparse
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
from ops.protected import private, put

# Isolated executors have exactly one key. The owner cannot create the validator's receipts.
STAGES = {
    "custody": ("owner", "ops.custody"),
    "access": ("owner", "ops.custody"),
    "verify-access": ("owner", "ops.custody"),
    "prepare": ("owner", "ai.control_plane.inventory"),
    "observe": ("validator", "ai.control_plane.inventory"),
    "seal": ("owner", "ai.control_plane.inventory"),
    "primary": ("validator", "ops.protected"),
    "score": ("validator", "ops.protected"),
    "attest": ("validator", "ops.protected"),
    "begin": ("promoter", "ops.release_action"),
    "validation-smoke": ("validator", "ops.protected"),
    "validation-score": ("validator", "ops.protected"),
    "record": ("validator", "ops.release_action"),
    "commit": ("promoter", "ops.release_action"),
    "consumer-smoke": ("consumer", "ops.protected"),
    "consumer-score": ("validator", "ops.protected"),
    "confirm": ("promoter", "ops.release_action"),
}

STAGES["select"] = ("owner", "ai.control_plane.inventory")


def authorized_build(repo, sha, run_id, token, *, get=requests.get):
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
    check(action in {"promote", "rollback"}, "action")
    steps = [s for s in STAGES if s != "select"]
    return steps if action == "promote" else ["select"] + steps[steps.index("begin") :]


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
    if mode == "rollback":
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


def load(mode):
    keys = roots()
    envelope = read(private("CAMPAIGN"))
    account = os.environ["OILGAS_LOCATOR"]
    plan = signed(envelope, keys["owner"], "deployment", account)
    steps = validate(plan, keys, mode)
    folder = private("JOURNAL") / plan["operation"]
    folder.mkdir(mode=0o700, exist_ok=True)
    return envelope, account, plan, steps, keys, folder


def pending(data):
    envelope, account, plan, steps, keys, folder = data
    link = digest(envelope)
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
        receipt = signed(envelope, keys[actor], "stage", account)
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
    if name == "select":
        return [
            str(private("BUNDLE")),
            str(private("DBT_MANIFEST")),
            "select",
            "--config",
            str(private("OWNER_CONFIG")),
            "--target",
            target,
        ]
    if name in {"custody", "access", "verify-access", "prepare", "observe", "seal"}:
        paths = [str(private("BUNDLE")), str(private("DBT_MANIFEST"))]
        if name in {"custody", "access", "verify-access"}:
            return paths + [
                {
                    "custody": "transfer",
                    "access": "authorize",
                    "verify-access": "check",
                }[name],
                "--role",
                "OILGAS_VALIDATOR",
                "--role",
                "OILGAS_PROD_CONSUMER",
            ]
        args = paths + [name, "--proposal", str(private("PROPOSAL"))]
        if name != "prepare":
            args += ["--observation", str(private("OBSERVATION"))]
        if name != "observe":
            args += ["--config", str(private("OWNER_CONFIG"))]
        else:
            args += ["--local", str(private("LOCAL_REFERENCE"))]
        return args
    if name in {"primary", "score", "attest"}:
        return ["run" if name == "primary" else name, target]
    if name.endswith(("-smoke", "-score")):
        active = name.startswith("consumer")
        return [
            "run" if name.endswith("smoke") else "score",
            target,
            "--suite",
            "smoke",
            "--lane",
            "active" if active else "validation",
            "--operation",
            op,
            "--port",
            "8080" if active else "8081",
        ]
    return [name, plan["action"]]


def execute(data, name, link, target, actor):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    envelope, account, plan, steps, keys, folder = data
    expected, module = STAGES[name]
    check(
        actor == expected
        and all(
            "OILGAS_" + k.upper() + "_SIGNING_FILE" not in os.environ
            for k in keys
            if k != actor
        ),
        "wrong worker",
    )
    key = Ed25519PrivateKey.from_private_bytes(
        private(actor.upper() + "_SIGNING_FILE").read_bytes()
    )
    check(key.public_key().public_bytes_raw().hex() == keys[actor], "wrong identity")
    if name == "custody":
        d = plan["delivery"]
        check(
            authorized_build(
                d["repository"],
                plan["sha"],
                d["id"],
                private("GITHUB_READER_FILE").read_text().strip(),
            )
            == d["observed"],
            "delivery reference mismatch",
        )
    if name in {"custody", "access", "verify-access", "prepare", "observe", "seal"}:
        from ai.release.verify import verify

        manifest, graph, deployed = verify(private("BUNDLE"), private("DBT_MANIFEST"))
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
    if name == "attest" and not private("QUALIFICATION").is_file():
        raise PermissionError("independent qualification pending")
    status()
    check(pending(data) == (name, link, target), "concurrent dispatch")
    # Exclusive marker stays behind after a crash. Never repeat a possibly committed write.
    put(
        folder / (name + ".start"),
        dict(
            previous=link,
            started=datetime.now(timezone.utc).isoformat(),
            id=uuid4().hex,
        ),
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-m", module, *args],
        cwd=ROOT,
        capture_output=True,
        timeout=plan["timeout_seconds"],
        check=False,
    )
    check(proc.returncode == 0, "stage failed, reconcile protected journal")
    if name == "seal":
        from ai.control_plane.trust import decode

        target = decode(proc.stdout.strip().splitlines()[-1])["seal"]
        check(re.fullmatch(HEX, target), "seal missing")
    if name in {"score", "validation-score", "consumer-score"}:
        observed = digest(
            read(
                private(
                    {
                        "score": "PRIMARY_PROOFS",
                        "validation-score": "PRE_SMOKE",
                        "consumer-score": "POST_SMOKE",
                    }[name]
                )
            )
        )
        check(observed.encode() in proc.stdout, "score substitution")
    else:
        observed = None
    check(
        datetime.now(timezone.utc)
        < datetime.fromisoformat(envelope["body"]["expires"]),
        "expired dispatch",
    )
    receipt = dict(
        previous=link,
        name=name,
        operation=plan["operation"],
        actor=actor,
        result="completed",
        scores=observed,
        evidence=digest([module, proc.stdout.hex(), proc.returncode]),
        target=target,
    )
    put(
        folder / (name + ".json"),
        _sign(key, "stage", account, envelope["body"]["expires"], receipt),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["promote", "rollback"])
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    status()
    data = load(args.action)
    while True:
        name, link, target = pending(data)
        if name is None:
            print("Controller sequence complete", link)
            break
        actor = STAGES[name][0]
        print("Pending", name, "worker", actor, flush=True)
        if args.check or os.environ.get("OILGAS_ACTOR") != actor:
            break
        execute(data, name, link, target, actor)


if __name__ == "__main__":
    main()
