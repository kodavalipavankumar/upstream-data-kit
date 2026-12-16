"""Synthetic loopback boundary tests. No billable calls and no qualifying evidence."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock, AsyncMock
from uuid import uuid4

import requests
import uvicorn
from ai.control_plane.api import Gateway
from ai.control_plane.serve import Access, Consumer, present, resolve_access
from ai.control_plane.threads import Threads, Conflict
from ai.release.snapshot import digest
from ops.account import serving_grants, inference_grants


class Storage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.db"
        self.now = 100
        self.worker = lambda: Threads(
            self.path, b"w" * 32, ttl=8, clock=lambda: self.now
        )
        self.store = self.worker()
        self.claims = dict(
            tenant="t",
            principal="u",
            role="r",
            scopes=["a"],
            model="m",
            release="b",
            policy="p",
            seal="f",
        )
        self.scope = self.store.binding(self.claims)

    def commit(self):
        first = self.store.begin(self.scope, "client-request-123")
        self.store.finish(first, {"metric": "SECRET-METRIC"}, "DIRECT", "OK", {})
        return first

    def test_restart_isolation_deletion(self):
        t = self.commit()
        self.assertNotIn(b"SECRET-METRIC", self.path.read_bytes())
        worker = self.worker()
        for field in self.claims:
            other = worker.binding(dict(self.claims, **{field: "z"}))
            with self.assertRaises(PermissionError):
                worker.begin(other, uuid4().hex, t.handle, 1)
            with self.assertRaises(PermissionError):
                worker.delete(other, t.handle)
        with self.assertRaises(Conflict):
            worker.begin(self.scope, "client-request-123")
        pending = worker.begin(self.scope, uuid4().hex, t.handle, 1)
        self.assertEqual(pending.context, dict(metric="SECRET-METRIC"))
        self.store.delete(self.scope, t.handle)
        self.assertFalse(worker.active(pending))
        with self.assertRaises(Conflict):
            worker.finish(pending, {}, "DIRECT", "OK", {})

    def test_atomic_concurrency_recovery(self):
        t = self.commit()

        def submit(_):
            try:
                return self.worker().begin(
                    self.scope, uuid4().hex, t.handle, 1, timeout=2
                )
            except Conflict:
                return None

        with ThreadPoolExecutor(6) as ex:
            (pending,) = [p for p in ex.map(submit, range(12)) if p]
        self.now += 3
        replacement = submit(1)
        self.assertTrue(self.store.active(replacement))
        with self.assertRaises(Conflict):
            self.store.finish(pending, {}, "DIRECT", "OK", {})
        self.store.finish(replacement, {}, "DIRECT", "OK", {})
        with self.assertRaises(Conflict):
            self.store.begin(self.scope, uuid4().hex, t.handle, 1)
        self.now += 9
        with self.assertRaises(PermissionError):
            self.store.begin(self.scope, uuid4().hex, t.handle, 2)

    def test_index_bounds_and_expiration(self):
        for rev in (-1, True, 0.1, "x", 2**75):
            with self.assertRaises(ValueError):
                self.store.begin(self.scope, uuid4().hex, revision=rev)
        t = self.store.begin(self.scope, uuid4().hex)
        self.now += 9
        self.store.cleanup()
        self.assertFalse(self.store.active(t))

    def test_presentation_no_receipt_leakage(self):
        result = dict(
            path="DIRECT",
            status="OK",
            evidence={"a": dict(columns=["X"], rows=[["5"]], sql="sensitive")},
            receipts={"sql": "sensitive"},
            synthesis=dict(chart=dict(task="a", x="X", series=["X"]), tables=["a"]),
        )
        rendered = present(result, dict(paths=["DIRECT"]))
        self.assertNotIn("sensitive", str(rendered))
        self.assertEqual(rendered["synthesis"], result["synthesis"])
        with self.assertRaises(PermissionError):
            present(result, dict(paths=["MULTI"]))
        for payload in ("<img src=x>", "javascript:x", {"sql": "x"}):
            result["evidence"]["a"]["rows"] = [[payload]]
            with self.assertRaises(PermissionError):
                present(result, dict(paths=["DIRECT"]))

    def test_revoke_in_flight(self):
        access = Access(
            "a", "p", "r", "t", ("structured",), "u", ("R0009", "s", "e"), "active"
        )
        m = dict(
            release="R0009",
            runtime=dict(
                paths=["DIRECT"], model="m", harness="h", control="c", serving="s"
            ),
            seal="b",
        )
        output = dict(
            manifest=digest(m),
            evidence={},
            synthesis={},
            request="id",
            calls=1,
            path="DIRECT",
            status="OK",
            receipts={},
        )
        for phase in ("readback", "return", "cancel"):
            audit = Mock()
            c = Consumer(
                lambda: nullcontext(Mock()), None, self.store, None, audit=audit
            )
            pair = (access, m, "2026-01-01")
            c.current = Mock(side_effect=[pair, None if phase == "readback" else pair])
            with (
                patch("ai.control_plane.serve.Investigation") as engine,
                patch("ai.control_plane.serve.resolve_access", return_value=None),
            ):
                engine.return_value.ask = AsyncMock(return_value=output)
                with self.assertRaises((PermissionError, TimeoutError)):
                    asyncio.run(
                        c.ask(
                            "metric",
                            idempotency=uuid4().hex,
                            cancelled=lambda: phase == "cancel",
                        )
                    )
            if phase != "return":
                audit.assert_not_called()
        with self.store.transaction() as db:
            self.assertEqual(
                db.execute("select distinct state from invocation").fetchall(),
                [("FAILED",)],
            )

    def test_inference_grants(self):
        self.assertEqual(
            list(inference_grants()),
            [
                "GRANT DATABASE ROLE SNOWFLAKE.CORTEX_AGENT_USER TO ROLE OILGAS_PROD_CONSUMER;",
                "GRANT DATABASE ROLE SNOWFLAKE.CORTEX_ANALYST_USER TO ROLE OILGAS_PROD_CONSUMER;",
                "GRANT DATABASE ROLE SNOWFLAKE.AI_FUNCTIONS_USER TO ROLE OILGAS_PROD_CONSUMER;",
                "GRANT USE AI FUNCTION AI_COMPLETE ON ACCOUNT TO ROLE OILGAS_PROD_CONSUMER;",
            ],
        )

    def test_secure_view_grants_and_denial(self):
        grants = [s for s in serving_grants() if s.endswith("OILGAS_PROD_CONSUMER;")]
        self.assertEqual(
            grants,
            [
                "GRANT SELECT ON VIEW OILGAS_OPS.CONTROL_PLANE.CALLER_ENTITLEMENTS TO ROLE OILGAS_PROD_CONSUMER;"
            ],
        )
        run = Mock(role="OILGAS_PROD_CONSUMER")
        run.sql.return_value.fetchone.return_value = ("a", "p", run.role)
        with patch(
            "ai.control_plane.serve.route", return_value=("R0009", "a" * 64, "e")
        ):
            a = ("t", "structured", "b" * 64)
            for scopes in (
                [],
                [a, a],
                [a, ("other", "knowledge", "b" * 64)],
                [("t", "root", "b" * 64)],
            ):
                run.sql.return_value.fetchall.return_value = scopes
                with self.assertRaises(PermissionError):
                    resolve_access(run, "active")
            run.sql.return_value.fetchall.return_value = [a]
            self.assertEqual(resolve_access(run, "active").scopes, ("structured",))
        with patch("ai.control_plane.serve.route", return_value=None):
            with self.assertRaises(PermissionError):
                resolve_access(run, "active")


class Loopback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.block = threading.Event()
        cls.enter = threading.Event()
        cls.stop = threading.Event()

        def dispatch(action, token, args, stop, cid):
            if action == "delete":
                return dict(status="deleted")
            question = args["question"]
            if question == "secret":
                raise RuntimeError(token)
            if question == "deny":
                raise PermissionError
            if question == "wait":
                cls.enter.set()
                stop.wait(2)
                cls.stop.set()
            return dict(status="OK")

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.host = "http://127.0.0.1:" + str(sock.getsockname()[1])
        cls.server = uvicorn.Server(
            uvicorn.Config(
                Gateway(dispatch, lambda: False, timeout=0.45, limit=1),
                ws="none",
                lifespan="off",
                access_log=False,
                log_level="critical",
            )
        )
        cls.worker = threading.Thread(
            target=cls.server.run, kwargs=dict(sockets=[sock]), daemon=True
        )
        cls.worker.start()
        for _ in range(500):
            if cls.server.started:
                break
            time.sleep(0.01)
        if not cls.server.started:
            raise RuntimeError("loopback startup")
        cls.s = requests.Session()
        cls.s.trust_env = False
        cls.headers = {
            "Authorization": "Bearer testcredentialonly",
            "Idempotency-Key": "test-idempotent-request",
        }

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.worker.join(5)
        cls.s.close()

    def send(self, q):
        return self.s.post(
            self.host + "/v1/investigations",
            json=dict(question=q),
            headers=self.headers,
            timeout=4,
        )

    def test_status_contract(self):
        self.assertEqual(self.s.get(self.host + "/live", timeout=2).status_code, 200)
        self.assertEqual(self.s.get(self.host + "/ready", timeout=2).status_code, 503)
        seen = set()
        for q, code in [("ok", 200), ("secret", 503), ("deny", 403)]:
            response = self.send(q)
            self.assertEqual(response.status_code, code)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn("testcredential", response.text)
            seen.add(response.json()["correlation"])
        self.assertEqual(len(seen), 3)
        self.assertEqual(
            self.s.delete(
                self.host + "/v1/conversations/" + "a" * 32,
                headers=self.headers,
                timeout=2,
            ).status_code,
            200,
        )

    def test_input(self):
        path = self.host + "/v1/investigations"
        self.assertEqual(
            self.s.post(path, json=dict(question="x"), timeout=2).status_code, 401
        )
        for raw in (
            "{}",
            '{"question":"x","role":"owner"}',
            '{"question":"y","question":"x"}',
            '{"question":"x","revision":true}',
            '{"question":NaN}',
            "z" * 8500,
        ):
            response = self.s.post(
                path,
                data=raw,
                headers={**self.headers, "Content-Type": "application/json"},
                timeout=2,
            )
            self.assertEqual(response.status_code, 400)

    def test_busy_and_cancel(self):
        with ThreadPoolExecutor(1) as ex:
            first = ex.submit(self.send, "wait")
            self.assertTrue(self.enter.wait(2))
            with requests.Session() as other:
                other.trust_env = False
                self.assertEqual(
                    other.post(
                        self.host + "/v1/investigations",
                        json=dict(question="ok"),
                        headers=self.headers,
                        timeout=2,
                    ).status_code,
                    429,
                )
            self.assertEqual(first.result().status_code, 504)
            self.assertTrue(self.stop.wait(2))
