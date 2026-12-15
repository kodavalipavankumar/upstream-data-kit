"""Local recovery drill for a single trusted executor. Never a Snowflake authorization boundary."""

from contextlib import contextmanager
import json
import re
import sqlite3
from ai.release.snapshot import canonical, digest


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check(actual, approved, revoked):
    require(actual == approved, "definition, access or snapshot drift")
    require(actual["ready"] is True and actual["sealed"] is True, "unready or writable")
    require(
        not revoked.intersection(
            [*actual["documents"], actual["source"], actual["corpus"], digest(actual)]
        ),
        "revocation",
    )
    require(
        actual["source"] and actual["corpus"] and actual["artifacts"],
        "missing snapshot",
    )
    nodes = actual["nodes"]
    seen = set()

    def walk(key, path):
        require(key in nodes and key not in path, "missing or cyclic dependency")
        if key in seen:
            return
        node = nodes[key]
        require(
            node["definition"] and node["grants"] and node["kind"], "missing evidence"
        )
        if node["kind"] == "agent":
            require(
                re.fullmatch(r"VERSION\$[1-9][0-9]*", node["version"])
                and node["version"] != "VERSION$1"
                and node["version"] == node["default"],
                "unpinned",
            )
            require(key.startswith(actual["namespace"] + "."), "foreign agent")
        for dep in node["depends"]:
            walk(dep, path | {key})
        seen.add(key)

    walk(actual["namespace"] + ".MASTER_ORCHESTRATOR", set())
    require(seen == set(nodes), "disconnected objects")


class Registry:
    def __init__(self, path, inspect, route, gate, harness):
        self.inspect, self.route, self.gate, self.harness = (
            inspect,
            route,
            gate,
            harness,
        )
        self.db = sqlite3.connect(path, timeout=0, isolation_level=None)
        self.db.executescript("""
            create table if not exists bundles(id text primary key, manifest blob, attestation blob);
            create table if not exists active(slot integer primary key check(slot=1), id text);
            create table if not exists pending(slot integer primary key check(slot=1), op text, old text, new text);
            create table if not exists events(seq integer primary key, op text, action text, id text, at_utc default current_timestamp);
            create table if not exists revoked(doc text primary key);
        """)

    @contextmanager
    def lock(self):
        self.db.execute("begin immediate")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def event(self, op, action, rid):
        self.db.execute(
            "insert into events(op,action,id) values(?,?,?)", (op, action, rid)
        )

    def active(self):
        return (self.one("select id from active") or (None,))[0]

    def validate(self, rid, manifest):
        observed = self.inspect(rid)
        require(manifest["id"] == rid, "wrong release")
        check(
            observed,
            manifest,
            {r[0] for r in self.db.execute("select doc from revoked")},
        )
        return digest(observed)

    def seal(self, rid, independently_rebuilt):
        with self.lock():
            proof = self.validate(rid, independently_rebuilt)
            self.db.execute(
                "insert into bundles values(?,?,null)",
                (rid, canonical(independently_rebuilt)),
            )
            self.event(proof, "SEALED", rid)

    def attest(self, rid):
        with self.lock():
            raw, prior = self.one(
                "select manifest,attestation from bundles where id=?", rid
            )
            require(not prior, "already attested")
            h = self.validate(rid, json.loads(raw))
            cases = self.gate(rid)
            require(
                set(cases) == set(self.harness["cases"])
                and cases
                and all(v is True for v in cases.values()),
                "critical gate",
            )
            proof = canonical(
                {
                    "manifest": h,
                    "harness": digest(self.harness),
                    "results": digest(cases),
                }
            )
            self.db.execute("update bundles set attestation=? where id=?", (proof, rid))
            self.event(h, "VALIDATED", rid)

    def verified(self, rid):
        row = self.one("select manifest,attestation from bundles where id=?", rid)
        require(row and row[1], "unvalidated")
        attested = json.loads(row[1])
        require(
            attested["harness"] == digest(self.harness)
            and attested["manifest"] == self.validate(rid, json.loads(row[0])),
            "stale proof",
        )
        return rid

    def switch(self, op, old, new, rollback=False):
        with self.lock():
            if self.one(
                "select 1 from events where op=? and id=? and action='ACTIVE'", op, new
            ):
                require(
                    self.active() == new == self.route.get()
                    and not self.one("select 1 from pending")
                    and self.one(
                        "select 1 from events where op=? and id is ? and action=?",
                        op,
                        old,
                        "ROLLED_BACK" if rollback else "SUPERSEDED",
                    ),
                    "idempotency conflict",
                )
                return self.verified(new)
            require(
                not self.one("select 1 from events where op=?", op), "reused operation"
            )
            require(
                not self.one("select 1 from pending")
                and self.active() == old == self.route.get()
                and old != new,
                "route conflict",
            )
            if rollback:
                require(
                    self.one(
                        "select 1 from events where id=? and action='ACTIVE'", new
                    ),
                    "never active",
                )
            self.verified(new)
            self.db.execute("insert into pending values(1,?,?,?)", (op, old, new))
            self.event(op, "ROLLBACK_PENDING" if rollback else "PROMOTING", new)
        try:
            with self.lock():
                require(
                    self.one("select op from pending") == (op,)
                    and self.route.get() == old,
                    "lost operation",
                )
                self.route.set(self.verified(new))
                require(
                    self.route.get() == new and self.route.smoke(new), "consumer smoke"
                )
                self.verified(new)
                self.db.execute("insert or replace into active values(1,?)", (new,))
                self.db.execute("delete from pending")
                self.event(op, "ROLLED_BACK" if rollback else "SUPERSEDED", old)
                self.event(op, "ACTIVE", new)
        except Exception:
            self.recover()
            raise

    def recover(self):
        with self.lock():
            row = self.one("select op,old,new from pending")
            if row:
                op, old, new = row
                require(self.route.get() in (old, new, None), "unknown external route")
                try:
                    if old:
                        self.verified(old)
                except (ValueError, KeyError):
                    old = None
                self.route.set(old)
                if old and not self.route.smoke(old):
                    old = None
                    self.route.set(None)
                require(self.route.get() == old, "failed compensation")
                self.db.execute("insert or replace into active values(1,?)", (old,))
                self.event(op, "RECOVERED", old)
                self.db.execute("delete from pending")

    def revoke(self, doc):
        with self.lock():
            self.db.execute("insert or ignore into revoked values(?)", (doc,))
            rid = self.route.get()
            if rid:
                observed = self.inspect(rid)
            if rid and doc in [
                *observed["documents"],
                observed["source"],
                observed["corpus"],
                digest(observed),
            ]:
                self.route.set(None)
                self.db.execute("delete from active")
                self.event("revoke", "QUARANTINED", rid)

    def retained(self):
        # Conservative dry run. Retain all sealed/validated releases and pending references.
        return {r[0] for r in self.db.execute("select id from bundles")}
