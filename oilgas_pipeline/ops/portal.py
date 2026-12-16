"""Run one authenticated portal process behind TLS. No role or account from HTTP."""

import argparse
import asyncio
from contextlib import contextmanager, ExitStack
import hmac
import logging
import os
from pathlib import Path
from threading import Lock
from time import monotonic

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import snowflake.connector as sf
from ai.control_plane.api import Gateway, Unauthenticated
from ai.control_plane.serve import Consumer
from ai.control_plane.threads import Threads
from ai.control_plane.trust import AttestedReader, builds
from ai.release.snapshot import canonical, digest
from ops import allowance
from ops.session import Run


class Portal:
    def __init__(self, lane="active"):
        env = os.environ
        self.lane = lane
        self.role = {
            "active": "OILGAS_PROD_CONSUMER",
            "validation": "OILGAS_VALIDATOR",
        }[lane]
        self.account = env["SNOWFLAKE_ACCOUNT"]
        self.locator = env["OILGAS_LOCATOR"]
        self.reader = AttestedReader(
            env["OILGAS_INVENTORIES"],
            env["OILGAS_OWNER_PUBLIC"],
            env["OILGAS_VALIDATOR_PUBLIC"],
            self.locator,
        )
        self.binding = builds()["serving"]
        key = Path(env["OILGAS_SESSION_KEY_FILE"]).read_bytes()
        self.store = Path(env["OILGAS_PRIVATE_STATE"]).resolve(strict=True) / lane
        self.threads = Threads(self.store / "threads.db", key)
        self.audit = AESGCM(hmac.digest(key, b"audit/v1", "sha256"))
        self.lock = Lock()
        self.ok_until = 0

    def ready(self):
        self.threads.cleanup()
        allowance.status()
        return self.ok_until > monotonic() and self.binding == builds()["serving"]

    def connect(self, token, cid, deadline):
        if deadline <= monotonic():
            raise TimeoutError
        try:
            con = sf.connect(
                account=self.account,
                authenticator="oauth",
                token=token,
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
        except sf.errors.DatabaseError as exc:
            if getattr(exc, "sqlstate", "") == "08001" or exc.errno in {390303, 390318}:
                raise Unauthenticated from None
            raise
        try:
            r = Run(con)
            r.role = self.role
            r.deadline = deadline
            r.sql("use secondary roles none")
            loc, role, user, org, acct = r.sql(
                "select current_account(),current_role(),current_user(),current_organization_name(),current_account_name()"
            ).fetchone()
            if (
                not user
                or loc != self.locator
                or role != self.role
                or self.account.upper() not in {loc, org + "-" + acct}
                or (self.lane == "validation" and user != "OILGAS_VALIDATOR_SVC")
            ):
                raise PermissionError("caller")
            r.user = user
            return r
        except BaseException:
            con.close()
            raise

    def __call__(self, action, token, args, stop, cid):
        deadline = monotonic() + 110
        with ExitStack() as stack:
            # Verify the caller with metadata only, before admission and warehouse use.
            initial = self.connect(token, cid, deadline)
            stack.callback(initial.con.close)
            if stop.is_set():
                raise TimeoutError
            holds = [
                stack.enter_context(
                    allowance.lease(
                        "portal_" + cid, "portal", binding=self.binding, seconds=115
                    )
                )
            ]
            guard = Lock()

            def check():
                if stop.is_set() or monotonic() >= deadline:
                    raise TimeoutError
                for hold in holds:
                    hold.check()

            @contextmanager
            def session():
                check()
                run = self.connect(token, cid, deadline)
                try:
                    if run.user != initial.user:
                        raise PermissionError("identity drift")
                    check()
                    run.sql("use warehouse OILGAS_PROD_QUERY_WH")
                    yield run
                    check()
                finally:
                    run.con.close()

            def reserve(kind, request):
                if kind not in {"planning", "agent"}:
                    raise PermissionError("unpriced feature")
                with guard:
                    check()
                    held = stack.enter_context(
                        allowance.lease(
                            digest([cid, request, kind]),
                            kind,
                            binding=self.binding,
                            seconds=115,
                        )
                    )
                    holds.append(held)
                    check()

            def audit(trace, result):
                check()
                event = dict(
                    trace=dict(
                        trace, correlation=cid, reservations=[h.id for h in holds]
                    ),
                    result=result,
                    principal=self.threads.binding([self.locator, initial.user]),
                    role=initial.role,
                )
                nonce = os.urandom(12)
                record = nonce + self.audit.encrypt(
                    nonce, canonical(event), cid.encode()
                )
                with (self.store / (cid + ".bin")).open("xb") as stream:
                    stream.write(record)
                    stream.flush()
                    os.fsync(stream.fileno())

            consumer = Consumer(
                session, self.reader, self.threads, reserve, lane=self.lane, audit=audit
            )
            try:
                if action == "delete":
                    consumer.remove(**args)
                    value = dict(status="deleted")
                elif action == "ask":
                    value = asyncio.run(
                        consumer.ask(
                            **args,
                            cancelled=stop.is_set,
                            timeout=deadline - monotonic(),
                        )
                    )
                elif action == "probe":
                    consumer.current()
                    value = dict(status="ready")
                else:
                    raise ValueError("operation")
                check()
            except BaseException:
                with self.lock:
                    self.ok_until = 0
                raise
        with self.lock:
            self.ok_until = monotonic() + 30
        return value


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--lane", choices=["active", "validation"], default="active")
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    if bool(args.cert) != bool(args.key) or (
        args.host != "127.0.0.1" and (not args.cert or args.lane == "validation")
    ):
        parser.error("use TLS or loopback, validation is loopback only")
    logging.getLogger("snowflake.connector").setLevel(logging.CRITICAL + 1)
    portal = Portal(args.lane)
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
