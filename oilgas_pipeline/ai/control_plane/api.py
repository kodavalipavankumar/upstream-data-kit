"""Nonstreaming ASGI transport. The client cannot select an identity or a target."""

import asyncio
import json
import re
from threading import Event
from uuid import uuid4

from ai.control_plane.threads import Conflict
from ai.control_plane.trust import decode


class Unauthenticated(Exception):
    pass


def header(scope, key):
    values = [
        value.decode("ascii") for name, value in scope["headers"] if name.lower() == key
    ]
    if len(values) > 1:
        raise ValueError("ambiguous header")
    return values[0] if values else ""


async def parse(scope, receive):
    if scope.get("query_string"):
        raise ValueError("unexpected parameters")
    method, path = scope["method"], scope["path"]
    if method == "GET" and path in {"/live", "/ready"}:
        return path, None, {}
    delete = re.fullmatch("/v1/conversations/([a-f0-9]{32})", path)
    if not (
        delete
        and method == "DELETE"
        or method == "POST"
        and path == "/v1/investigations"
    ):
        raise LookupError
    auth = re.fullmatch(
        r"Bearer ([A-Za-z0-9._~+/\-=]{12,12288})", header(scope, b"authorization"), re.I
    )
    if not auth:
        raise Unauthenticated
    raw = bytearray()
    while True:
        event = await receive()
        if event["type"] != "http.request":
            raise ConnectionAbortedError
        raw.extend(event["body"])
        if len(raw) > 8192:
            raise ValueError("body size")
        if not event.get("more_body"):
            break
    if delete:
        if raw:
            raise ValueError("body")
        return "delete", auth[1], dict(conversation=delete[1])
    if (
        header(scope, b"content-type").lower().split(";")[0].strip()
        != "application/json"
    ):
        raise ValueError("media type")
    body = decode(raw.decode("utf8"))
    key = header(scope, b"idempotency-key")
    if (
        type(body) is not dict
        or body.keys() - {"resource"}
        not in ({"question"}, {"question", "conversation", "revision"})
        or body.get("resource", "investigation")
        not in ("investigation", "mcp", "structured", "documents")
        or not isinstance(body["question"], str)
        or not body["question"].strip()
        or len(body["question"].encode()) > 4000
        or "\x00" in body["question"]
        or not re.fullmatch("[a-zA-Z0-9_-]{16,80}", key)
        or (
            "conversation" in body
            and (
                type(body["revision"]) is not int
                or not 0 < body["revision"] < 2**53
                or not isinstance(body["conversation"], str)
                or not re.fullmatch("[a-f0-9]{32}", body["conversation"])
            )
        )
    ):
        raise ValueError("request")
    return "ask", auth[1], dict(body, idempotency=key)


class Gateway:
    def __init__(self, dispatch, ready, timeout=115, limit=4):
        self.dispatch, self.ready, self.timeout = dispatch, ready, timeout
        self.pool = asyncio.Semaphore(limit)

    async def __call__(self, scope, receive, send):
        cid = uuid4().hex
        stop = Event()
        watcher = None

        async def respond(status, data):
            raw = json.dumps(
                dict(correlation=cid, **data), allow_nan=False, separators=(",", ":")
            ).encode()
            headers = [
                (b"cache-control", b"no-store"),
                (b"content-type", b"application/json"),
                (b"x-content-type-options", b"nosniff"),
            ]
            if status == 401:
                headers.append((b"www-authenticate", b"Bearer"))
            await send(dict(type="http.response.start", status=status, headers=headers))
            await send(dict(type="http.response.body", body=raw))

        async def disconnect():
            while (await receive())["type"] != "http.disconnect":
                pass
            stop.set()

        if scope["type"] != "http":
            return
        try:
            try:
                action, token, args = await asyncio.wait_for(parse(scope, receive), 5)
            except (ValueError, TypeError, RecursionError):
                return await respond(400, dict(error="invalid_request"))
            except LookupError:
                return await respond(404, dict(error="not_found"))
            if action == "/live":
                return await respond(200, dict(status="live"))
            if action == "/ready":
                if not await asyncio.to_thread(self.ready):
                    raise RuntimeError
                return await respond(200, dict(status="ready"))
            if self.pool.locked():
                return await respond(429, dict(error="busy"))
            await self.pool.acquire()
            # Busy slots stay occupied until the real work drains, even after disconnect.
            work = asyncio.create_task(
                asyncio.to_thread(self.dispatch, action, token, args, stop, cid)
            )

            def done(future):
                self.pool.release()
                if not future.cancelled():
                    future.exception()

            work.add_done_callback(done)
            watcher = asyncio.create_task(disconnect())
            finished, _ = await asyncio.wait(
                [work, watcher],
                timeout=self.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watcher in finished or stop.is_set():
                return
            if not finished:
                raise TimeoutError
            result = work.result()
            return await respond(200, result)
        except ConnectionAbortedError:
            return
        except Unauthenticated:
            code, error = 401, "unauthenticated"
        except PermissionError:
            code, error = 403, "forbidden"
        except Conflict:
            code, error = 409, "turn_conflict"
        except TimeoutError:
            code, error = 504, "timeout"
        except Exception:
            code, error = 503, "unavailable"
        finally:
            stop.set()
            if watcher:
                watcher.cancel()
        await respond(code, dict(error=error))
