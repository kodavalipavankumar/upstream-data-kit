"""Read-only comparison of two independent, sanitized exports."""

from pathlib import Path
import json
import argparse
from ai.release.snapshot import digest


def compare(expected, observed):
    required = {
        "definitions",
        "grants",
        "versions",
        "source",
        "corpus",
        "stage",
        "search",
        "model",
        "policies",
        "agents",
        "dependencies",
    }
    gaps = required - set(expected) | (required - set(observed))
    for key in expected.keys() | observed.keys():
        if (
            key not in expected
            or key not in observed
            or digest(expected[key]) != digest(observed[key])
        ):
            gaps.add(key)
        elif key in required and not expected[key]:
            gaps.add(key)
    return sorted(gaps)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("sealed", type=Path)
    p.add_argument("observed", type=Path)
    a = p.parse_args()
    diff = compare(
        json.loads(a.sealed.read_bytes()), json.loads(a.observed.read_bytes())
    )
    print("Drift or missing evidence fields", len(diff))
    raise SystemExit(bool(diff))
