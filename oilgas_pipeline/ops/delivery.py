"""Owner-side authenticated handoff, separate from candidate execution and acceptance."""

import argparse
import base64
from datetime import datetime, timezone
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

import requests

from ai.control_plane.qualification import check
from ai.control_plane.trust import ROOT, read, atomic, signed, builds, decode
from ai.ci.semantic import Target
from ai.release.archive import inspect
from ai.release.handoff import DBT, REPORTS, commitment
from ai.release.package import package
from ai.release.snapshot import digest, sha
from ops import allowance
from ops.lifecycle import roots, load, locked, validate
from ops.protected import private

RUNS = {
    "ci": ("ci", "main", {"offline"}),
    "native_git": ("sync", "main", {"sync"}),
    "development": ("release", "lab-candidate", {"candidate"}),
    "comparison": ("compare", "lab-compare", {"comparison"}),
    "stage": ("production", "lab-production", {"candidate", "control-handoff"}),
    "deploy": ("production", "lab-production", {"candidate", "control-handoff"}),
}


class Pending(Exception):
    """Provider operation not yet known to have completed."""


class Refused(Pending):
    """Provider returned an explicit denial before accepting a dispatch."""


def positive(value):
    check(re.fullmatch("[1-9][0-9]*", str(value)), "numeric provider identity")
    return str(value)


def verify_run(binding, phase, run, jobs, manifest=None, packet=None):
    workflow, branch, required = RUNS[phase]
    rid = positive(run["id"])
    check(
        run["head_sha"] == binding["sha"]
        and run["head_branch"] == branch
        and run["path"] == ".github/workflows/" + workflow + ".yml"
        and run["run_attempt"] == 1
        and run["event"] == "workflow_dispatch"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["repository"]["id"] == run["head_repository"]["id"] == binding["repo"]
        and jobs["total_count"] == len(required) == len(jobs["jobs"])
        and {j["name"]: j["conclusion"] for j in jobs["jobs"]}
        == dict.fromkeys(required, "success")
        and all(
            str(j["run_id"]) == rid
            and j["head_sha"] == binding["sha"]
            and j["run_attempt"] == 1
            for j in jobs["jobs"]
        ),
        "untrusted delivery run",
    )
    check(
        all(
            s["conclusion"] == "success"
            for j in jobs["jobs"]
            for s in j["steps"]
            if not s["name"].startswith("Post ")
        ),
        "skipped or failed delivery step",
    )
    marker = None
    if phase in {"stage", "deploy", "development"}:
        mode = "deploy" if phase == "development" else phase
        marker = commitment(manifest, mode, rid, packet)
        labels = [
            s["name"]
            for j in jobs["jobs"]
            for s in j["steps"]
            if s["name"].startswith("Delivery ")
        ]
        check(labels == ["Delivery " + marker], "artifact substitution")
    if phase == "comparison":
        check(
            run["display_title"]
            == "compare " + binding["dev_release"] + " " + binding["sha"],
            "comparison target",
        )
    return dict(
        id=rid,
        phase=phase,
        repo=binding["repo"],
        owner=binding["owner"],
        sha=binding["sha"],
        run_number=run["run_number"],
        marker=marker,
        jobs=digest(jobs),
        finished=run["updated_at"],
    )


def github(binding, path, *, submit=None):
    name = binding["repository"]
    check(
        re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", name)
        and name == os.environ["OILGAS_REPOSITORY"],
        "private repository",
    )
    token = (
        private("GITHUB_READER_FILE" if submit is None else "GITHUB_DISPATCH_FILE")
        .read_text()
        .strip()
    )
    response = requests.request(
        "GET" if submit is None else "POST",
        "https://api.github.com/repos/" + name + path,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        },
        json=submit,
        timeout=(5, 25),
        allow_redirects=False,
    )
    if submit is not None and response.status_code in {401, 403, 429}:
        raise Refused(
            "provider denied dispatch, reconcile access or retry after its reset"
        )
    if (
        response.status_code in {429, 502, 503, 504}
        or response.status_code == 403
        and response.headers.get("x-ratelimit-remaining") == "0"
    ):
        raise Pending("provider temporarily unavailable")
    check(response.status_code == 200, "private provider request failed")
    return response.json()


def lookup(binding, phase, run_id, manifest=None, packet=None):
    rid = positive(run_id)
    path = "/actions/runs/" + rid
    run = github(binding, path)
    check(positive(run["id"]) == rid, "provider identity")
    if run["status"] != "completed":
        raise Pending("job has not finished")
    return verify_run(
        binding, phase, run, github(binding, path + "/jobs"), manifest, packet
    )


def server_run(binding, phase):
    """Read-only alternate final stage and deploy receipts from an approved Server."""
    cfg = binding["azure"]
    base = os.environ["OILGAS_AZURE_PROJECT"].rstrip("/")
    url = urlsplit(base)
    check(
        url.scheme == "https"
        and url.hostname
        and not (url.username or url.password or url.query or url.fragment)
        and cfg["project"] == base
        and phase in {"stage", "deploy"},
        "private Server binding",
    )
    selected = cfg.get(
        phase, os.environ.get("OILGAS_AZURE_" + phase.upper() + "_RUN_ID")
    )
    if not selected:
        raise Pending("Server build submission pending")
    rid = positive(selected)
    token = private("AZURE_READER_FILE").read_text().strip()
    response = requests.get(
        base + "/_apis/build/builds/" + rid + "?api-version=7.0",
        auth=("", token),
        allow_redirects=False,
        timeout=(5, 25),
    )
    check(response.status_code == 200, "Server build readback")
    run = response.json()
    if run["status"] != "completed":
        raise Pending("Server job incomplete")
    return run, rid


def azure(binding, phase, manifest, packet=None):
    cfg = binding["azure"]
    run, rid = server_run(binding, phase)
    marker = commitment(manifest, phase, rid, packet)
    check(
        str(run["id"]) == rid
        and run["definition"]["id"] == cfg["definition"]
        and run["repository"]["id"] == cfg["repository"]
        and run["sourceBranch"] == "refs/heads/main"
        and run["sourceVersion"] == binding["sha"]
        and run["reason"] == "manual"
        and run["result"] == "succeeded"
        and [t for t in run["tags"] if t.startswith("delivery-")]
        == ["delivery-" + marker],
        "untrusted Server delivery",
    )
    return dict(
        id=rid,
        phase=phase,
        marker=marker,
        sha=run["sourceVersion"],
        finished=run["finishTime"],
        build=digest(run),
    )


def prerequisite(binding):
    info = github(binding, "")
    check(
        info["private"] is True
        and info["full_name"] == binding["repository"]
        and info["id"] == binding["repo"]
        and info["owner"]["id"] == binding["owner"],
        "private repository binding",
    )
    # The DEV archive is reconstructed by an independent custodian between the two hosted phases.
    dev_folder = private("DEV_BUNDLE")
    dev = read(dev_folder / "candidate.json")
    inspect(dev_folder, dev)
    check(
        dev["environment"] == "DEV"
        and dev["release"] == binding["dev_release"]
        and dev["commit"] == binding["sha"]
        and dev["source"] == binding["snapshot"]
        and dev["corpus"] == binding["corpus"]
        and dev["config"]["as_of"] == binding["as_of"],
        "unrelated DEV graph",
    )
    results = {
        k: lookup(binding, k, binding[k], dev)
        for k in ("ci", "native_git", "development", "comparison")
    }
    check(len(set(r["id"] for r in results.values())) == 4, "replayed run")
    return results


def dispatch(binding, manifest, phase, folder):
    """Reserve before POST. Once intent is durable retry only via provider query."""
    intent = folder / (phase + ".start")
    receipt = folder / (phase + ".run")
    path = "/actions/workflows/production.yml"
    # Only a durable, explicit refusal permits another POST. Timeouts or lost
    # responses always follow the authenticated run-number lookup below.
    retry = 0
    refusal = folder / (intent.name + ".refused")
    while refusal.exists():
        check(read(refusal) == dict(intent=digest(read(intent))), "dispatch conflict")
        retry += 1
        intent = folder / f"{phase}.{retry:08d}.start"
        refusal = folder / (intent.name + ".refused")
    if not intent.exists():
        check(not receipt.exists(), "delivery receipt without intent")
        check(
            private("GITHUB_DISPATCH_FILE").read_text().strip(),
            "missing dispatch binding",
        )
        permit = private(phase.upper() + "_PERMIT").read_text().strip()
        job = allowance.verify(
            decode(base64.b64decode(permit, altchars=b"-_", validate=True)),
            allowance._public(),
            "job-v1",
        )
        scope = job["dispatch"]
        action = "candidate-PROD-" + manifest["release"] + "-" + phase
        now = datetime.now(timezone.utc).timestamp()
        state = allowance.status()
        with allowance.database(read=True) as db:
            hold = db.execute(
                "select state,feature,binding,policy,expires from spend_leases where id=?",
                (job["id"],),
            ).fetchall()
        check(
            job["operation"] == action
            and job["feature"] == "candidate"
            and job["attempt"] == 1
            and job["binding"] == binding["sha"]
            and job["issued_at"] <= now < job["expires"]
            and scope
            == dict(
                workflow="production.yml",
                job="candidate",
                ref="refs/heads/lab-production",
                owner_id=str(binding["owner"]),
                repo_id=str(binding["repo"]),
                run_number=positive(scope["run_number"]),
            )
            and len(hold) == 1
            and hold[0][0] == "hosted"
            and hold[0][1:]
            == ("candidate", binding["sha"], state["policy"], job["expires"]),
            "unreserved hosted dispatch",
        )
        head = github(binding, "/git/ref/heads/lab-production")
        check(head["object"]["sha"] == binding["sha"], "delivery branch drift")
        fields = {k: binding[k] for k in ("snapshot", "corpus", "sha", "as_of")}
        inputs = dict(
            fields,
            phase=phase,
            release_id=manifest["release"],
            mode="dbt",
            allowance=permit,
        )
        atomic(
            intent,
            dict(
                binding=digest(binding),
                phase=phase,
                permit=digest(permit),
                id=job["id"],
                number=scope["run_number"],
            ),
        )
        try:
            result = github(
                binding,
                path + "/dispatches",
                submit=dict(ref="lab-production", inputs=inputs),
            )
        except Refused:
            atomic(refusal, dict(intent=digest(read(intent))))
            raise
        atomic(receipt, dict(id=positive(result["workflow_run_id"])))
    record = read(intent)
    check(
        record["binding"] == digest(binding) and record["phase"] == phase,
        "changed authorization",
    )
    if not receipt.exists():
        runs = github(
            binding,
            path
            + "/runs?head_sha="
            + binding["sha"]
            + "&event=workflow_dispatch&branch=lab-production&per_page=100",
        )
        matches = [
            r for r in runs["workflow_runs"] if str(r["run_number"]) == record["number"]
        ]
        if len(matches) != 1:
            raise Pending("ambiguous dispatch, reconcile existing workflow")
        atomic(receipt, dict(id=positive(matches[0]["id"])))
    rid = read(receipt)["id"]
    run = github(binding, "/actions/runs/" + positive(rid))
    check(
        str(run["run_number"]) == record["number"]
        and run["head_sha"] == binding["sha"]
        and run["run_attempt"] == 1,
        "wrong workflow attempt",
    )
    if run["status"] != "completed":
        raise Pending("workflow in progress")
    check(
        run["conclusion"] == "success",
        "workflow failed, reconcile candidate before any new dispatch",
    )
    return rid


def packet_receipt(folder, dbt):
    record = read(folder / "handoff.json")
    check(
        record["members"]
        == {k: sha((dbt if k in DBT else folder) / k) for k in DBT + REPORTS},
        "changed handoff member",
    )
    return record["packet"]


def run_archive(binding, manifest, phase, folder):
    """Reconcile from stage contents and exact local bytes on every interrupted action."""
    result = folder / (phase + ".json")
    if result.exists():
        check(read(result)["manifest"] == digest(manifest), "archive conflict")
        return
    from ops.lifecycle import lease_attempt

    invocation = digest([digest(binding), phase])
    attempt = lease_attempt(invocation)
    sequence = len(list(folder.glob(phase + ".*.start"))) + 1
    args = [str(private("BUNDLE")), phase, "--attempt", str(attempt)]
    if phase == "fetch":
        args += ["--dbt", str(private("DBT_MANIFEST"))]
    env = dict(
        os.environ,
        OILGAS_LIFECYCLE_RUN=invocation,
        DEPLOY_ENV="PROD",
        RELEASE_ID=manifest["release"],
        REVIEWED_SHA=binding["sha"],
        SNAPSHOT=binding["snapshot"],
        AS_OF=binding["as_of"],
        CORPUS=binding["corpus"],
    )
    atomic(
        folder / f"{phase}.{sequence:08d}.start",
        dict(
            attempt=attempt,
            manifest=digest(manifest),
            permit=allowance.status()["policy"],
        ),
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "ai.release.archive", *args],
        env=env,
        cwd=ROOT,
        capture_output=True,
        timeout=binding["timeout_seconds"],
        check=False,
    )
    check(proc.returncode == 0, "archive interrupted, reconcile lease and stage")
    row = decode(proc.stdout.splitlines()[-1])
    check(
        row["manifest"] == digest(manifest) and row["action"] == phase, "archive result"
    )
    atomic(result, row)


def accepted(binding, manifest, folder, *, resume):
    check(
        manifest["release"] == binding["release"]
        and manifest["environment"] == "PROD"
        and digest(manifest) == binding["artifact"],
        "delivery approval mismatch",
    )
    observations = prerequisite(binding)
    for phase in ("stage", "deploy"):
        if "azure" not in binding:
            rid = (
                dispatch(binding, manifest, phase, folder)
                if resume
                else read(folder / (phase + ".run"))["id"]
            )
        if phase == "deploy" and resume:
            if "azure" in binding:
                run, _ = server_run(binding, phase)
                check(
                    run["sourceVersion"] == binding["sha"]
                    and run["result"] == "succeeded",
                    "Server deploy incomplete",
                )
            run_archive(binding, manifest, "fetch", folder)
        packet = (
            packet_receipt(private("BUNDLE"), private("DBT_MANIFEST"))
            if phase == "deploy"
            else None
        )
        if "azure" in binding:
            observations[phase] = azure(binding, phase, manifest, packet)
        else:
            observations[phase] = lookup(binding, phase, rid, manifest, packet)
        if phase == "stage" and resume:
            run_archive(binding, manifest, "prepare", folder)
            run_archive(binding, manifest, "approve", folder)
    from ai.release.verify import verify

    actual, graph, _ = verify(private("BUNDLE"), private("DBT_MANIFEST"))
    check(
        actual == manifest and graph["review_digest"] == binding["review"],
        "delivered bundle mismatch",
    )
    check(
        datetime.fromisoformat(observations["stage"]["finished"].replace("Z", "+00:00"))
        < datetime.fromisoformat(
            observations["deploy"]["finished"].replace("Z", "+00:00")
        ),
        "deployment chronology",
    )
    return observations


def draft(binding, observations):
    evidence = {
        k: digest(observations[k])
        for k in ("ci", "native_git", "development", "comparison")
    }
    evidence.update(
        artifact=binding["artifact"],
        source=binding["snapshot"],
        review=binding["review"],
        entitlement=allowance.status()["policy"],
    )
    return dict(
        protocol="deployment/2",
        operation=binding["operation"],
        action="promote",
        target=None,
        release=binding["release"],
        sha=binding["sha"],
        prior=binding["prior"],
        roots=digest(roots()),
        components=builds(),
        timeout_seconds=binding["timeout_seconds"],
        evidence=evidence,
        delivery=dict(binding=digest(binding), observations=digest(observations)),
    )


def execute(action):
    envelope = read(private("DELIVERY"))
    binding = signed(
        envelope, roots()["owner"], "delivery", os.environ["OILGAS_LOCATOR"]
    )
    check(
        os.environ["OILGAS_ACTOR"] == "owner"
        and all(
            not os.getenv("OILGAS_" + k.upper() + "_SIGNING_FILE")
            for k in roots()
            if k != "owner"
        ),
        "delivery worker",
    )
    check(
        type(binding["timeout_seconds"]) is int and binding["timeout_seconds"] > 0,
        "worker deadline",
    )
    _, manifest = package(
        Target("PROD", binding["release"]),
        binding["snapshot"],
        binding["as_of"],
        commit=binding["sha"],
        corpus=binding["corpus"],
        thin=False,
    )
    check(
        digest(manifest) == binding["artifact"]
        and manifest["config"]["review_digest"] == binding["review"],
        "unreviewed artifact",
    )
    scope = allowance.status()
    check(
        scope["remaining_milli"] > 0 and not scope["expired_pending"],
        "unresolved allowance",
    )
    if action == "preflight":
        print(
            "DEV prerequisites",
            digest(prerequisite(binding)),
            "artifact",
            digest(manifest),
        )
        return
    folder = private("JOURNAL") / ("delivery-" + digest(binding))
    folder.mkdir(mode=0o700, exist_ok=True)
    check(not folder.is_symlink(), "invalid delivery journal")
    with locked(folder):
        observed = accepted(binding, manifest, folder, resume=action == "resume")
        plan = draft(binding, observed)
        validate(plan, roots(), "promote")
        if action == "verify":
            check(load("promote")[2] == plan, "dispatch detached from delivery")
        else:
            for name, data in (("observed", observed), ("proposal", plan)):
                path = folder / (name + ".json")
                if not path.exists():
                    atomic(path, data)
                check(read(path) == data, "receipt substitution")
        print("Observed", digest(observed), "owner review required", digest(plan))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preflight", "resume", "verify"])
    try:
        execute(parser.parse_args().action)
    except Pending as exc:
        print(str(exc), flush=True)
        sys.exit(75)
