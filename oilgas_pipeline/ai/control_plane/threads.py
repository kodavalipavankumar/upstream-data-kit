"""Atomic, encrypted conversation state for workers sharing a local disk.

Only validated, typed context is retained. A replay returns a conflict and can
never cause another model call. Sequence numbers are part of the client contract.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from ai.release.snapshot import canonical, digest


class Conflict(Exception):
    pass


@dataclass(frozen=True)
class Ticket:
    handle: str
    revision: int
    request: str
    scope: str
    context: dict | None


class Threads:
    def __init__(self, database, key, ttl=600, clock=time.time):
        if len(key) != 32 or not 1 <= ttl <= 86400:
            raise ValueError("session key or retention")
        self.path = Path(database).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cipher = AESGCM(key)
        self.secret = hmac.digest(key, b"thread-key-v1", "sha256")
        self.clock = clock
        self.ttl = ttl
        with self.transaction() as db:
            db.execute("""create table if not exists conversation(
              handle text primary key, binding text not null, revision integer not null,
              expires real not null, context blob, pending text, deadline real)""")
            db.execute("""create table if not exists invocation(
              id text primary key, expires real not null, state text, request text unique,
              started real, latency_ms integer, path text, trace text)""")

    def binding(self, claims):
        return hmac.new(self.secret, canonical(claims), hashlib.sha256).hexdigest()

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("pragma secure_delete=on")
            db.execute("begin immediate")
            yield db
            db.commit()
        finally:
            db.close()

    def expire(self, db, now):
        db.execute("delete from conversation where expires<=?", (now,))
        db.execute("delete from invocation where expires<=?", (now,))
        db.execute(
            """update invocation set state='INTERRUPTED' where state='PENDING'
          and request in (select pending from conversation where deadline<=?)""",
            (now,),
        )
        db.execute(
            "update conversation set pending=null,deadline=null where deadline<=?",
            (now,),
        )

    def cleanup(self):
        with self.transaction() as db:
            self.expire(db, self.clock())

    def begin(self, binding, idempotency, handle=None, revision=0, *, timeout=120):
        if (
            not isinstance(idempotency, str)
            or not re.fullmatch("[a-zA-Z0-9_-]{16,80}", idempotency)
            or type(revision) is not int
            or not 0 <= revision < 2**53
            or not 0 < timeout <= 120
            or (handle is None and revision != 0)
            or (
                handle is not None
                and (
                    not isinstance(handle, str)
                    or not re.fullmatch("[a-f0-9]{32}", handle)
                    or revision < 1
                )
            )
        ):
            raise ValueError("turn parameters")
        request = uuid4().hex
        key = self.binding([binding, idempotency])
        with self.transaction() as db:
            now = self.clock()
            self.expire(db, now)
            if db.execute("select 1 from invocation where id=?", (key,)).fetchone():
                raise Conflict("request already received")
            prior = None
            if handle is None:
                handle = uuid4().hex
                db.execute(
                    "insert into conversation values(?,?,0,?,null,null,null)",
                    (handle, binding, now + self.ttl),
                )
            else:
                row = db.execute(
                    "select revision,context,pending from conversation where handle=? and binding=?",
                    (handle, binding),
                ).fetchone()
                if not row:
                    raise PermissionError("unknown conversation")
                if row[0] != revision or row[2]:
                    raise Conflict("stale or busy")
                raw = row[1]
                prior = json.loads(
                    self.cipher.decrypt(
                        raw[:12], raw[12:], canonical([handle, binding, revision])
                    )
                )
            db.execute(
                "update conversation set pending=?,deadline=? where handle=?",
                (request, now + timeout, handle),
            )
            db.execute(
                "insert into invocation values(?,?,'PENDING',?,?,null,null,null)",
                (key, now + max(self.ttl, timeout), request, now),
            )
        return Ticket(handle, revision, request, binding, prior)

    def active(self, t):
        with self.transaction() as db:
            now = self.clock()
            return bool(
                db.execute(
                    """select 1 from conversation where handle=? and binding=? and revision=? and pending=? and expires>? and deadline>?""",
                    (t.handle, t.scope, t.revision, t.request, now, now),
                ).fetchone()
            )

    def finish(self, t, context, path, status, trace):
        if not isinstance(context, dict) or len(canonical(context)) > 32768:
            raise ValueError("invalid conversation state")
        nonce = os.urandom(12)
        encrypted = nonce + self.cipher.encrypt(
            nonce, canonical(context), canonical([t.handle, t.scope, t.revision + 1])
        )
        with self.transaction() as db:
            now = self.clock()
            changed = db.execute(
                """update conversation set revision=revision+1,context=?,expires=?,pending=null,deadline=null
             where handle=? and binding=? and revision=? and pending=? and expires>? and deadline>?""",
                (
                    encrypted,
                    now + self.ttl,
                    t.handle,
                    t.scope,
                    t.revision,
                    t.request,
                    now,
                    now,
                ),
            ).rowcount
            if changed != 1:
                raise Conflict("lost turn")
            if (
                db.execute(
                    """update invocation set state=?,path=?,latency_ms=cast((?-started)*1000 as integer),trace=?
                where request=? and state='PENDING'""",
                    (status, path, now, digest(trace), t.request),
                ).rowcount
                != 1
            ):
                raise Conflict("lost request")

    def fail(self, t):
        with self.transaction() as db:
            db.execute(
                "update conversation set pending=null, deadline=null where handle=? and binding=? and pending=?",
                (t.handle, t.scope, t.request),
            )
            db.execute(
                "update invocation set state='FAILED' where request=? and state='PENDING'",
                (t.request,),
            )

    def delete(self, binding, handle):
        with self.transaction() as db:
            self.expire(db, self.clock())
            if (
                db.execute(
                    "delete from conversation where handle=? and binding=?",
                    (handle, binding),
                ).rowcount
                != 1
            ):
                raise PermissionError("unknown conversation")
