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
    validate(claims, env, job)
    return token
