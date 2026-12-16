"""Offline historical verification using pinned original bytes, never today's renderer."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import json

PIPE = Path(__file__).resolve().parents[2]
MIGRATION = PIPE.parent / ".local/git-migration"
RUN = PIPE / "reports/runtime"
F = RUN / "release-r0002-f"
SCORE = "efea8cd9eaeeb4d6a888fb56841508cf6400b73776422b222d7bdd71142f4dba"


def check(data, pin):
    if hashlib.sha256(data).hexdigest() != pin:
        raise ValueError("historical byte mismatch")


def original():
    from io import BytesIO

    raw = (MIGRATION / "original-workspace.zip").read_bytes()
    check(raw, "151d0415db22d82d96aa5576683cc4bbed0ab19ce26e2b21888398dd1363f5d2")
    check(
        (MIGRATION / "commit-map.json").read_bytes(),
        "0f027228cf569febb7038844cce77ac4f08fe9a45b563045170a1aa069f03f29",
    )
    with ZipFile(BytesIO(raw)) as z:
        files = {i.filename: z.read(i) for i in z.infolist()}
        if len(files) != len(z.infolist()):
            raise ValueError("duplicate archive entry")
    raw = Path(__file__).with_name("reviewed_sources.json").read_bytes()
    check(raw, "47cb8c420856499c297bf9629a66fad738ce6e9780ffba9bb6d3fd5b926cc369")
    reviewed = json.loads(raw)
    for name, pin in {
        **reviewed["other"],
        **{"oilgas_pipeline/" + k: v for k, v in reviewed["package"].items()},
    }.items():
        check(files[name] if name in files else (PIPE.parent / name).read_bytes(), pin)
    return files


def replay():
    with TemporaryDirectory() as folder:
        base = Path(folder) / "oilgas_pipeline"
        for name, raw in original().items():
            if name.startswith("oilgas_pipeline/"):
                dst = Path(folder) / name
                if not dst.resolve().is_relative_to(base.resolve()):
                    raise ValueError("archive path")
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw)
        for src in [
            PIPE / "reports/optimized-primary.jsonl",
            RUN / "DEVR0002-corpus.json",
            *RUN.glob("primary*.json"),
            *[
                F / (k + ".json")
                for k in (
                    "seal",
                    "candidate",
                    "late-primary",
                    "independent15f",
                    "stageindependent15f",
                    "worker-receipt",
                    "reviews",
                )
            ],
        ]:
            dst = base / src.relative_to(PIPE)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        env = {
            **os.environ,
            "OILGAS_VALIDATION_CATALOG": str(
                Path.home() / ".upstream-data-kit/validation.jsonl"
            ),
        }
        run = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "docs/implementation/score_primary.py",
            ],
            cwd=base,
            env=env,
            capture_output=True,
            timeout=120,
        )
        if run.returncode:
            raise ValueError("private historical replay failed")
        name = "scored-" + SCORE[:16] + ".json"
        data = (base / F.relative_to(PIPE) / name).read_bytes()
        check(data, "35075ed330dcc94294080b856ba14e96394fd8aba6a08e6b2a7707c70eeab910")
        check(
            json.dumps(
                json.loads(data), sort_keys=True, separators=(",", ":")
            ).encode(),
            SCORE,
        )
        if data != (F / name).read_bytes() or len(json.loads(data)["cases"]) != 60:
            raise ValueError("frozen cases")
        print("Historical failed release reproduced", SCORE)


if __name__ == "__main__":
    replay()
