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
        r"@OILGAS_GOLD_(DEV|PROD)\.OPS\.WORK_R\d+/(source|rendered)", stage
    ):
        raise ValueError("stage")
    rows = cur.execute(f"LIST {stage}/").fetchall()
    if len(rows) != len(expected):
        raise ValueError("stage inventory")
    with TemporaryDirectory() as temp:
        for rel, checksum in expected.items():
            if not re.fullmatch(r"[\w./-]+", rel) or ".." in rel or rel.startswith("/"):
                raise ValueError("stage path")
            dest = Path(temp) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            cur.execute(f"GET {stage}/{rel} '{dest.parent.as_uri()}/'").fetchall()
            if not dest.is_file() or sha(dest) != checksum:
                raise ValueError("stage digest mismatch")
        verify(Path(temp), expected)


class Candidate:
    """Trusted caller supplies reviewed local package, verified snapshot and disposable schema."""

    def __init__(self, cur, manifest, directory, approved_snapshot):
        self.t = Target(manifest["environment"], manifest["release"])
        self.cur = cur
        if (
            self.t.env != "DEV"
            or manifest["state"] != "PACKAGED"
            or not manifest["commit"]
        ):
            raise PermissionError("only committed DEV candidates")
        if manifest["source"] != approved_snapshot or not approved_snapshot:
            raise ValueError("unapproved source")
        if self.cur.execute("select current_role()").fetchone()[0] != "OILGAS_DEV_CI":
            raise PermissionError("DEV CI role")
        self.cur.execute("USE SECONDARY ROLES NONE")
        self.stage = "@" + self.t.db + ".OPS.WORK_" + self.t.release
        self.root = Path(directory) / "rendered"
        self.manifest = manifest
        self.journal = Path(directory) / "attempt.jsonl"
        if self.journal.exists():
            raise ValueError("reconcile existing attempt")
        verify(self.root, manifest["rendered"])

    def run(self, step, sql):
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

    def deploy_thin(self):
        if self.manifest["config"]["enable_corpus"]:
            raise ValueError("Search readiness must be independently probed")
        if self.manifest["mode"] in ("manual", "sql"):
            for sv in ("SV01", "SV06"):
                self.run(sv, self.text("semantic/" + sv + ".sql"))
        versions = {}
        for folder in [
            "volve_agent",
            "fracfocus_agent",
            "oilgas_flat",
            "toolset_agent",
            "master_orchestrator",
        ]:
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
