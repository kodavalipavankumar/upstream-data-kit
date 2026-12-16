"""Candidate-only Snowflake operations. No stable agent or control-plane writes."""

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ai.ci.semantic import Target
from ai.release.package import pin, sha, digest, verify


def named(rows):
    names = set()
    for row in rows:
        fields = {str(k).lower(): str(v) for k, v in row.items()}
        for field in ("name", "version", "version_name"):
            if re.fullmatch(r"VERSION\$\d+", fields.get(field, "")):
                names.add(fields[field])
    return names


def readback(cur, stage, expected):
    if not re.fullmatch(
        r"@OILGAS_GOLD_(DEV|PROD)\.(OPS\.(?:WORK|SEALED)_R\d+/(source|rendered)|AI_R\d+\.ORIGINALS)",
        stage,
    ):
        raise ValueError("stage")
    rows = cur.execute(f"LIST {stage}/").fetchall()
    if len(rows) != len(expected):
        raise ValueError("stage inventory")
    with TemporaryDirectory() as temp:
        for rel, checksum in expected.items():
            if not re.fullmatch(r"[\w./-]+", rel) or any(
                part in ("", ".", "..") for part in rel.split("/")
            ):
                raise ValueError("stage path")
            dest = Path(temp) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            cur.execute(f"GET {stage}/{rel} '{dest.parent.as_uri()}/'").fetchall()
            if not dest.is_file() or sha(dest) != checksum:
                raise ValueError("stage digest mismatch")
        verify(Path(temp), expected)


class Candidate:
    """Trusted caller supplies reviewed local package, verified snapshot and disposable schema."""

    def __init__(self, cur, manifest, directory, approved_snapshot, *, hold=None):
        self.t = Target(manifest["environment"], manifest["release"])
        from ai.knowledge.authorization import future

        future(self.t)
        self.cur = cur
        self.hold = hold
        if (
            (self.t.env == "PROD" and not manifest["config"]["enable_corpus"])
            or manifest["state"] != "PACKAGED"
            or not manifest["commit"]
        ):
            raise PermissionError("committed candidates only, full scope in PROD")
        if manifest["source"] != approved_snapshot or not approved_snapshot:
            raise ValueError("unapproved source")
        role = "OILGAS_DEV_CI" if self.t.env == "DEV" else "OILGAS_PROD_DEPLOY"
        self.cur.execute("USE SECONDARY ROLES NONE")
        if self.cur.execute("select current_role(), current_user()").fetchone() != (
            role,
            role + "_SVC",
        ):
            raise PermissionError("dedicated build identity")
        from ai.release.package import package

        version = None
        if "dbt.sql" in manifest["rendered"]:
            body = (Path(directory) / "rendered" / "dbt.sql").read_text(encoding="utf8")
            version = re.search(r"DBT_VERSION = '([0-9.]+)'", body)[1]
        _, canonical_manifest = package(
            self.t,
            approved_snapshot,
            manifest["config"]["as_of"],
            commit=manifest["commit"],
            corpus=manifest["corpus"],
            mode=manifest["mode"],
            version=version,
            thin=not manifest["config"]["enable_corpus"],
        )
        if manifest != canonical_manifest:
            raise ValueError("candidate is not a reproducible clean checkout")
        self.stage = "@" + self.t.db + ".OPS.WORK_" + self.t.release
        self.root = Path(directory) / "rendered"
        self.manifest = manifest
        self.journal = Path(directory) / "attempt.jsonl"
        if self.journal.exists():
            raise ValueError("reconcile existing attempt")
        verify(self.root, manifest["rendered"])
        self.journal.touch(exist_ok=False)
        self.staged = False

    def run(self, step, sql):
        if self.hold is not None and step not in {
            "cleanup_inventory",
            "suspend_indexing",
            "suspend_serving",
        }:
            self.hold.check()
        status = "FAILED"
        try:
            self.cur.execute(sql)
            status = "OK"
        finally:
            with self.journal.open("a", encoding="utf8") as f:
                f.write(
                    json.dumps(
                        dict(
                            step=step,
                            release=self.t.release,
                            statement=digest(sql),
                            query_id=self.cur.sfqid,
                            status=status,
                        )
                    )
                    + "\n"
                )
        return self.cur

    def text(self, name):
        path = self.root / name
        if sha(path) != self.manifest["rendered"][name]:
            raise ValueError("artifact changed")
        return path.read_text(encoding="utf8")

    def snapshot(self):
        if self.cur.execute("LIST " + self.stage + "/").fetchall():
            raise ValueError("stage in use")
        for i, stmt in enumerate(self.text("snapshot.sql").split(";")):
            if stmt.strip():
                self.run(f"native_git_{i}", stmt)
        readback(self.cur, self.stage + "/source", self.manifest["inputs"])
        for rel in self.manifest["rendered"]:
            path = self.root / rel
            dest = self.stage + "/rendered/" + ("/".join(Path(rel).parts[:-1]))
            self.run(
                "upload",
                f"PUT '{path.resolve().as_uri()}' {dest.rstrip('/')}/ AUTO_COMPRESS=FALSE OVERWRITE=FALSE",
            )
        readback(self.cur, self.stage + "/rendered", self.manifest["rendered"])
        self.staged = True

    def verify_snapshot(self):
        """Resume only an exact full snapshot, before any candidate DDL is retried."""
        if (
            (self.t.env != "DEV" and not self.manifest["config"].get("review_digest"))
            or self.staged
            or self.journal.stat().st_size
        ):
            raise PermissionError("only a fresh staging recovery attempt")
        for kind, name in (("source", "inputs"), ("rendered", "rendered")):
            readback(self.cur, self.stage + "/" + kind, self.manifest[name])
        if len(
            self.run("reconciled_files", "LIST " + self.stage + "/").fetchall()
        ) != len(self.manifest["inputs"]) + len(self.manifest["rendered"]):
            raise ValueError("unexpected staging entry")
        self.staged = True

    def deploy_thin(self):
        if not self.staged:
            raise ValueError("unverified stage")
        if self.manifest["config"]["enable_corpus"]:
            raise ValueError("Search readiness must be independently probed")
        if self.manifest["mode"] in ("manual", "sql"):
            for sv in ("SV01", "SV06"):
                self.run(sv, self.text("semantic/" + sv + ".sql"))
        return self._agents(
            [
                "volve_agent",
                "fracfocus_agent",
                "oilgas_flat",
                "toolset_agent",
                "master_orchestrator",
            ]
        )

    def deploy_full(self, dbt_dir, corpus, ready):
        """Deploy only after the matching full dbt build. The caller owns the bounded Search window."""
        from ai.release.closure import resolve
        from ai.release.inventory import inventory

        if not self.staged:
            raise ValueError("unverified stage")
        if digest(corpus) != self.manifest["corpus"] or not corpus:
            raise ValueError("reviewed corpus mismatch")
        if "knowledge/authorization.json" in self.manifest["rendered"]:
            from ai.knowledge.authorization import for_manifest, validate_glossary
            from ops.session import records
            from ai.release.archive import inspect

            inspect(self.root.parent, self.manifest)
            validate_glossary(
                records(
                    self.run(
                        "verify_glossary",
                        "select * from " + self.t.schema("KNOWLEDGE") + ".GLOSSARY",
                    )
                ),
                for_manifest(self.manifest)["ontology"],
            )
            stage = f"@{self.t.db}.OPS.SEALED_{self.t.release}/rendered"
            readback(self.cur, stage, self.manifest["rendered"])
        inv = inventory(dbt_dir, self.t.env.lower(), self.t.release)
        files = {p: self.text(p) for p in self.manifest["rendered"]}
        dbt = json.loads((Path(dbt_dir) / "manifest.json").read_bytes())
        graph = resolve(files, self.manifest, dbt, inv)
        originals = {row["address"]: row["content_hash"] for row in corpus}
        if len(originals) != len(corpus):
            raise ValueError("original identity")
        readback(self.cur, "@" + self.t.ai + ".ORIGINALS", originals)
        for rel in sorted(files):
            if rel.startswith("tools/"):
                self.run(rel, self.text(rel))
            elif rel.startswith("search/"):
                for stmt in self.text(rel).split(";"):
                    if stmt.strip():
                        self.run(rel, stmt)
        for rel in files:
            if (
                rel.startswith("search/")
                and ready(self.t.ai + "." + Path(rel).stem, corpus) is not True
            ):
                raise ValueError("search unavailable")
        versions = self._agents(
            [
                n.split(".")[-1].lower()
                for n in graph["order"]
                if n.startswith(self.t.ai + ".") and n.split(".")[-1] in graph["agents"]
            ]
        )
        return graph, versions

    def _agents(self, folders):
        versions = {}
        for folder in folders:
            name = folder.upper()
            fqn = self.t.ai + "." + name
            spec = self.text(f"agents/{folder}/agent_spec.yaml")
            if "$$" in spec:
                raise ValueError("specification delimiter")
            self.run(name, f"CREATE AGENT {fqn} FROM SPECIFICATION $$ " + spec + " $$")

            def current():
                cur = self.run("versions", f"SHOW VERSIONS IN AGENT {fqn}")
                return named(
                    dict(zip([c[0] for c in cur.description], row))
                    for row in cur.fetchall()
                )

            before = current()
            if "VERSION$1" not in before:
                raise ValueError("unexpected initial version")
            self.run("commit_live", f"ALTER AGENT {fqn} COMMIT")
            before = current()
            self.run(
                "import",
                f"ALTER AGENT {fqn} ADD VERSION FROM {self.stage}/rendered/agents/{folder}/",
            )
            after = current()
            sql, _ = pin(self.t, name, before, after)
            self.run("pin", sql)
            versions[name] = next(iter(after - before))
        return versions
