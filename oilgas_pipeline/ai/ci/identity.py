"""Authenticate the exact dispatch before presenting a WIF assertion to Snowflake."""

JOBS = {
    "sync": ("GIT_SYNC", "main", "git"),
    "compare": ("DEV_COMPARE", "lab-compare", "compare"),
    "candidate": ("DEV_CI", "lab-candidate", "dev"),
    "production": ("PROD_DEPLOY", "lab-production", "prod"),
}


def validate(claims, env, job):
    _, branch, audience = JOBS[job]
    sha = env.get("REVIEWED_SHA", env.get("EXPECTED_SHA"))
    repo = env["GITHUB_REPOSITORY"]
    repo_id = env["GITHUB_REPOSITORY_ID"]
    owner_id = env["GITHUB_REPOSITORY_OWNER_ID"]
    owner, name = repo.split("/")
    ref = "refs/heads/" + branch
    workflow = "release" if job == "candidate" else job
    expected = {
        "repository": repo,
        "repository_id": repo_id,
        "repository_owner_id": owner_id,
        "sha": sha,
        "ref": ref,
        "event_name": "workflow_dispatch",
        "repository_visibility": "private",
        "workflow_ref": repo + "/.github/workflows/" + workflow + ".yml@" + ref,
        "iss": "https://token.actions.githubusercontent.com",
        "aud": "oilgas-" + audience + "-" + repo_id,
    }
    subjects = {
        f"repo:{path}:ref:{ref}"
        for path in (repo, f"{owner}@{owner_id}/{name}@{repo_id}")
    }
    if (
        not sha
        or env["GITHUB_SHA"] != sha
        or claims.get("sub") not in subjects
        or any(claims.get(k) != v for k, v in expected.items())
    ):
        raise PermissionError("WIF claim mismatch")


def dispatch(claims, env, job):
    import re

    validate(claims, env, job)
    owner, repo = env["GITHUB_REPOSITORY"].split("/")
    oid, rid = env["GITHUB_REPOSITORY_OWNER_ID"], env["GITHUB_REPOSITORY_ID"]
    if not all(
        re.fullmatch("[1-9][0-9]*", v)
        for v in (oid, rid, env["GITHUB_RUN_ID"], env["GITHUB_RUN_NUMBER"])
    ):
        raise PermissionError("unbound repository")
    subject = f"repo:{owner}@{oid}/{repo}@{rid}:ref:refs/heads/{JOBS[job][1]}"
    if (
        claims.get("sub") != subject
        or claims.get("workflow_sha") != env["GITHUB_SHA"]
        or claims.get("run_id") != env["GITHUB_RUN_ID"]
        or claims.get("run_number") != env["GITHUB_RUN_NUMBER"]
        or claims.get("run_attempt") != "1"
        or env.get("GITHUB_RUN_ATTEMPT") != "1"
        or not re.fullmatch("[a-f0-9]{40}", env["GITHUB_SHA"])
        or claims.get("runner_environment") != "github-hosted"
    ):
        raise PermissionError("untrusted dispatch")


def verify(token, env, job):
    import jwt

    public = jwt.PyJWKClient(
        "https://token.actions.githubusercontent.com/.well-known/jwks", timeout=10
    )
    key = public.get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token,
        key.key,
        algorithms=["RS256"],
        audience=env["OILGAS_AUDIENCE"],
        issuer="https://token.actions.githubusercontent.com",
        options={"require": ["exp", "iat", "nbf", "sub"]},
    )
    dispatch(claims, env, job)
    return token
