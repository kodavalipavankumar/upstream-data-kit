"""Run an installed, immutable portal build selected by the independently observed route.

Run one supervisor per loopback lane with its own OILGAS_FRESHNESS file. Installation
is a separate privileged operation. The service account must have read/execute only
on OILGAS_BUILDS/<git sha>/oilgas_pipeline and its locked .venv.
"""

import argparse
import os
from pathlib import Path
import re
import subprocess
import time

import requests

from ai.control_plane.trust import AttestedReader, HEX, read, signed
from ai.control_plane.broker import private_path
from ai.release.snapshot import digest


def selection(lane):
    """Select trust roots from protected installation policy, never from the attestation."""
    if any(k.endswith("_SIGNING_FILE") and v for k, v in os.environ.items()):
        raise PermissionError("service worker cannot hold signing keys")
    envelope = read(private_path("FRESHNESS"))
    hint = envelope["body"]["payload"]["seal"]
    if not re.fullmatch(HEX, hint):
        raise ValueError("seal")
    if os.getenv("OILGAS_RELEASE_ROOTS"):
        entry = read(private_path("RELEASE_ROOTS"))[hint]
        owner, validator = entry["owner"], entry["validator"]
        policy = Path(entry["policy"])
        if not policy.is_absolute() or policy.is_symlink():
            raise PermissionError("private broker policy")
    else:
        owner, validator = (
            os.environ["OILGAS_OWNER_PUBLIC"],
            os.environ["OILGAS_VALIDATOR_PUBLIC"],
        )
        policy = private_path("BROKER_POLICY")
    account = os.environ["OILGAS_LOCATOR"]
    state = signed(envelope, validator, "live-state", account)
    commit, seal, operation = state["commit"], state["seal"], state["operation"]
    if (
        not re.fullmatch("[a-f0-9]{40}", commit)
        or not re.fullmatch(HEX, state["serving"])
        or state["lane"] != lane
        or (lane == "canary") != bool(operation)
        or operation
        and not re.fullmatch("[a-zA-Z0-9_-]{1,64}", operation)
    ):
        raise PermissionError("route binding")
    rules = signed(read(policy), owner, "broker-policy", account)
    if rules["seal"] != seal or digest(rules) != state["binding"]:
        raise PermissionError("broker policy drift")
    return (commit, seal, operation, state["serving"], owner, validator, str(policy))


def start(selected, lane, port):
    commit, seal, operation, binding, owner, validator, policy = selected
    base = private_path("BUILDS", directory=True).resolve()
    folder = base / commit / "oilgas_pipeline"
    exe = folder / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if folder.resolve(strict=True) != folder or not exe.is_file():
        raise PermissionError("missing trusted installation")
    reader = AttestedReader(
        private_path("INVENTORIES", directory=True),
        owner,
        validator,
        os.environ["OILGAS_LOCATOR"],
    )
    snapshot, _ = reader.load(seal, installed=folder)
    cfg = snapshot["expected"]["runtime"]
    if (cfg["build_commit"], cfg["serving"]) != (commit, binding):
        raise PermissionError("installed component mismatch")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    env.update(
        OILGAS_SERVING_SEAL=seal,
        OILGAS_OWNER_PUBLIC=owner,
        OILGAS_VALIDATOR_PUBLIC=validator,
        OILGAS_BROKER_POLICY=policy,
    )
    proc = subprocess.Popen(
        [
            str(exe),
            "-B",
            "-s",
            "-m",
            "ops.portal",
            "--lane",
            lane,
            "--port",
            str(port),
            "--operation",
            operation,
        ],
        env=env,
        cwd=folder,
        stdin=subprocess.DEVNULL,
    )
    try:
        with requests.Session() as client:
            client.trust_env = False
            for _ in range(60):
                if proc.poll() is not None or selection(lane) != selected:
                    raise RuntimeError("worker exited or detached")
                try:
                    r = client.get(
                        f"http://127.0.0.1:{port}/ready",
                        timeout=(1, 10),
                        allow_redirects=False,
                    )
                    if (
                        r.status_code == 200
                        and r.json() == {"status": "ready"}
                        and proc.poll() is None
                    ):
                        return proc
                except requests.RequestException:
                    pass
                time.sleep(1)
        raise TimeoutError("worker failed readiness")
    except BaseException:
        stop(proc)
        raise


def stop(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=130)


def supervise(lane, port):
    current = child = None
    try:
        while True:
            try:
                wanted = selection(lane)
                if wanted != current or child is None or child.poll() is not None:
                    stop(child)
                    child = start(wanted, lane, port)
                    current = wanted
                    print("Ready", lane, wanted[0], flush=True)
            except Exception as exc:
                stop(child)
                current = child = None
                print("Unavailable", lane, type(exc).__name__, flush=True)
            time.sleep(2)
    finally:
        stop(child)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    ports = {"active": 8080, "validation": 8081, "canary": 8082}
    parser.add_argument("--lane", choices=ports, default="active")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    supervise(args.lane, args.port or ports[args.lane])
