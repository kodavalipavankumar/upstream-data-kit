"""Run one authenticated portal process behind TLS. No role or account from HTTP."""

import argparse
import asyncio
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hmac
import re
import time
import logging
import os
from threading import Lock
from time import monotonic

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import snowflake.connector as sf
from ai.control_plane.api import Gateway
from ai.control_plane.broker import SERVICES, authenticate, fresh, policy, private_path
from ai.control_plane.serve import Consumer
from ai.control_plane.threads import Threads
from ai.control_plane.trust import AttestedReader, builds
from ai.release.snapshot import canonical, digest
from ops import allowance
from ops.session import Run


class PortalRun(Run):
    """Only the submitting service may cancel its own tagged model query."""

    def sql(self, sql, label=None, params=None):
        if not re.match(
            r"(?is)^\s*select\s+(?:ai_complete|snowflake\.cortex\.data_agent_run)\(",
            sql,
        ):
            return super().sql(sql, label, params)
        self.guard()
        self.cur.execute_async(sql, params)
        qid = self.cur.sfqid
        if not qid or not re.fullmatch(r"[a-f0-9-]{36}", qid):
            raise TimeoutError("no submission handle")
        while True:
            try:
                self.guard()
                if monotonic() >= self.deadline:
                    raise TimeoutError
            except Exception:
                self.cancel_own(qid)
                raise TimeoutError("request withdrawn") from None
            state = self.con.get_query_status_throw_if_error(qid)
            if not self.con.is_still_running(state):
                break
            self.stop.wait(0.3)
        self.guard()
        self.cur.get_results_from_sfqid(qid)
        return self.cur

    def cancel_own(self, qid):
        proof = dict(query=qid, cancel=None, terminal=None)
        try:
            # This is an actual cancellation request, not terminal evidence.
            cancel = self.con.cursor()
            try:
                cancel.execute("select system$cancel_query(%s)", (qid,), timeout=5)
                proof["cancel"] = cancel.sfqid
            finally:
                cancel.close()
            while monotonic() < self.deadline:
                state = self.con.get_query_status(qid)
                if not self.con.is_still_running(state):
                    proof["terminal"] = state.name
                    break
                time.sleep(0.25)
        except Exception:
            pass
        finally:
            self.record(proof)


class Portal:
    def __init__(self, lane="active", operation=""):
        env = os.environ
        if (
            (lane == "canary") != bool(operation)
            or operation
            and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", operation)
        ):
            raise ValueError("canary operation")
        self.lane, self.operation = lane, operation
        self.role = SERVICES[lane]
        self.account = env["SNOWFLAKE_ACCOUNT"]
        self.locator = env["OILGAS_LOCATOR"]
        self.seal = env["OILGAS_SERVING_SEAL"]
        if env.get("OILGAS_ALLOWANCE_ISSUER") or any(
            env.get(f"OILGAS_{k}_SIGNING_FILE")
            for k in ("OWNER", "VALIDATOR", "CUSTODIAN", "PROMOTER", "CONSUMER")
        ):
            raise PermissionError("signer separation")
        self.reader = AttestedReader(
            private_path("INVENTORIES", directory=True),
            env["OILGAS_OWNER_PUBLIC"],
            env["OILGAS_VALIDATOR_PUBLIC"],
            self.locator,
        )
        self.binding = builds()["serving"]
        key = private_path("SESSION_KEY_FILE").read_bytes()
        self.store = private_path("PRIVATE_STATE", directory=True) / lane
        if self.store.is_symlink():
            raise PermissionError("state path")
        self.threads = Threads(self.store / "threads.db", key)
        self.audit = AESGCM(hmac.digest(key, b"audit/v1", "sha256"))
        self.credential = (
            "VALIDATOR_OAUTH_FILE" if lane == "validation" else "CONSUMER_OAUTH_FILE"
        )

    def verified(self):
        owner, observed = self.reader.load(self.seal)
        rules = policy(self.reader, self.seal, self.lane)
        state = fresh(self.reader, owner, observed, self.lane, self.operation, rules)
        if state["serving"] != self.binding:
            raise PermissionError("worker drift")
        return rules, state

    def key_current(self):
        current = hmac.digest(
            private_path("SESSION_KEY_FILE").read_bytes(), b"thread-key-v1", "sha256"
        )
        return hmac.compare_digest(self.threads.secret, current)

    def ready(self):
        # Only local, expiring attestations and remaining admission capacity.
        try:
            self.verified()
            return (
                private_path(self.credential).stat().st_size > 0
                and self.key_current()
                and allowance.ready(self.binding)
            )
        except Exception:
            return False

    def cleanup(self):
        rules = policy(self.reader, self.seal, self.lane)
        cutoff = time.time() - rules["retention_seconds"]
        self.threads.cleanup()
        # Long-term qualification archives are independently protected copies.
        for item in self.store.glob("*.bin"):
            if (
                not item.is_symlink()
                and re.fullmatch(r"[0-9a-f]{32}(?:-[a-f0-9-]{36})?\.bin", item.name)
                and item.stat().st_mtime < cutoff
            ):
                item.unlink()

    def connect(self, cid, deadline):
        if deadline <= monotonic():
            raise TimeoutError
        con = sf.connect(
            account=self.account,
            authenticator="oauth",
            token=private_path(self.credential).read_text().strip(),
            role=self.role,
            login_timeout=8,
            network_timeout=15,
            client_session_keep_alive=False,
            enable_server_session_keep_alive_auto_detection=False,
            session_parameters=dict(
                QUERY_TAG="OILGAS_API_" + cid,
                STATEMENT_TIMEOUT_IN_SECONDS=100,
                STATEMENT_QUEUED_TIMEOUT_IN_SECONDS=5,
                USE_CACHED_RESULT=False,
            ),
        )
        try:
            r = PortalRun(con)
            r.role = self.role
            r.query_tag = "OILGAS_API_" + cid
            r.deadline = deadline
            r.sql("use secondary roles none")
            loc, role, user, org, acct = r.sql(
                "select current_account(),current_role(),current_user(),current_organization_name(),current_account_name()"
            ).fetchone()
            if (
                loc != self.locator
                or role != self.role
                or user != role + "_SVC"
                or self.account.upper() not in {loc, org + "-" + acct}
            ):
                raise PermissionError("broker service identity")
            r.user = user
            return r
        except BaseException:
            con.close()
            raise

    def __call__(self, action, token, args, stop, cid):
        deadline = monotonic() + 110
        rules = policy(self.reader, self.seal, self.lane)
        delegate = authenticate(token, rules, self.lane, self.operation)
        snapshot, pins = self.reader.load(self.seal)
        state = fresh(self.reader, snapshot, pins, self.lane, self.operation, rules)
        if not self.ready():
            raise RuntimeError("admission unavailable")
        issued = datetime.now(timezone.utc).isoformat()
        guard = Lock()
        auth_queries = []
        with ExitStack() as stack:
            holds = [
                stack.enter_context(
                    allowance.lease(
                        "portal_" + cid, "portal", binding=self.binding, seconds=115
                    )
                )
            ]

            def check():
                if stop.is_set() or monotonic() >= deadline:
                    raise TimeoutError
                for hold in list(holds):
                    hold.check()
                current = policy(self.reader, self.seal, self.lane)
                if authenticate(token, current, self.lane, self.operation) != delegate:
                    raise PermissionError("delegation drift")
                latest = fresh(
                    self.reader, snapshot, pins, self.lane, self.operation, current
                )
                if latest["endpoint"] != state["endpoint"]:
                    raise PermissionError("release changed")
                if not self.key_current():
                    raise PermissionError("rotated key")

            @contextmanager
            def session():
                check()
                run = self.connect(cid, deadline)
                run.guard = check
                run.stop = stop
                run.record = lambda row: persist(
                    dict(
                        correlation=cid,
                        query_tag="OILGAS_API_" + cid,
                        service=self.role,
                        observations=row,
                        reservations=[h.id for h in holds],
                    ),
                    cid + "-" + row["query"],
                )
                try:
                    check()
                    run.sql("use warehouse OILGAS_PROD_QUERY_WH")
                    yield run
                    check()
                finally:
                    run.con.close()

            def attest(identity, owner, observed):
                check()
                live = fresh(
                    self.reader, owner, observed, self.lane, self.operation, rules
                )
                if (
                    identity.account != self.locator
                    or identity.tenant != delegate.tenant
                    or identity.pinned[1:] != (self.seal, state["endpoint"])
                    or identity.principal != self.role + "_SVC"
                    or identity.role != self.role
                    or live["endpoint"] != state["endpoint"]
                ):
                    raise PermissionError("authority mismatch")
                auth_queries.append(identity.authorization_query)

            def reserve(kind, request):
                if kind not in {"agent", "planning", "connector"}:
                    raise PermissionError("unpriced feature")
                with guard:
                    check()
                    holds.append(
                        stack.enter_context(
                            allowance.lease(
                                digest([cid, request, kind]),
                                kind,
                                binding=self.binding,
                                seconds=115,
                            )
                        )
                    )
                    check()
                    return holds[-1]

            def audit(trace, result):
                check()
                final_state = fresh(
                    self.reader, snapshot, pins, self.lane, self.operation, rules
                )
                event = dict(
                    trace=dict(
                        trace,
                        correlation=cid,
                        reservations=[h.id for h in holds],
                        decision=trace["status"],
                        lane=self.lane,
                        operation=self.operation,
                        authorization=list(auth_queries),
                        query_tag="OILGAS_API_" + cid,
                        started=issued,
                        completed=datetime.now(timezone.utc).isoformat(),
                        account=self.locator,
                        environment="PROD",
                        input=digest(
                            {k: v for k, v in args.items() if k != "idempotency"}
                        ),
                        idempotency=digest(args.get("idempotency")),
                        monitor=digest(state),
                        final_monitor=digest(final_state),
                    ),
                    result=result,
                    principal=digest(self.role + "_SVC"),
                    role=self.role,
                    delegate=delegate.subject,
                    tenant=delegate.tenant,
                    persona=delegate.persona,
                    policy=delegate.policy,
                    actor=delegate.actor,
                )
                event["trace"].update(
                    started_at=issued, finished_at=event["trace"]["completed"]
                )
                persist(event, cid)

            def persist(event, name):
                nonce = os.urandom(12)
                raw = canonical(event)
                if len(raw) > 32 * 1024**2 - 28:
                    raise ValueError("capture size")
                record = nonce + self.audit.encrypt(nonce, raw, name.encode())
                with (self.store / (name + ".bin")).open("xb") as stream:
                    stream.write(record)
                    stream.flush()
                    os.fsync(stream.fileno())

            consumer = Consumer(
                session,
                self.reader,
                self.threads,
                reserve,
                lane=self.lane,
                audit=audit,
                delegate=delegate,
                operation=self.operation,
                attest=attest,
            )
            if action == "delete":
                consumer.remove(**args)
                value = dict(status="deleted")
            elif action == "ask":
                value = asyncio.run(
                    consumer.ask(
                        **args, cancelled=stop.is_set, timeout=deadline - monotonic()
                    )
                )
            else:
                raise ValueError("operation")
            check()
            self.verified()
            if len(canonical(value)) > 4 * 1024**2 - 128:
                raise ValueError("response size")
            return value


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--lane", choices=["active", "canary", "validation"], default="active"
    )
    parser.add_argument("--operation", default="")
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    if bool(args.cert) != bool(args.key) or (
        args.host != "127.0.0.1" and (not args.cert or args.lane != "active")
    ):
        parser.error("use TLS or loopback, validation is loopback only")
    logging.getLogger("snowflake.connector").setLevel(logging.CRITICAL + 1)
    portal = Portal(args.lane, args.operation)
    if args.cleanup:
        return portal.cleanup()
    uvicorn.run(
        Gateway(portal, portal.ready),
        host=args.host,
        port=args.port,
        ssl_certfile=args.cert,
        ssl_keyfile=args.key,
        ws="none",
        lifespan="off",
        access_log=False,
        proxy_headers=False,
        server_header=False,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=120,
        limit_concurrency=16,
        h11_max_incomplete_event_size=16384,
    )


if __name__ == "__main__":
    main()
