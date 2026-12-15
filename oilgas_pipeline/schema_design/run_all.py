"""Rerun every script in schema_design in order and save each one's output under results/.

    python run_all.py                     everything (about 15 minutes)
    python run_all.py --skip-slow         leave out the 7-minute WITSML curve census
    python run_all.py --step keys --step diagram

Step 1 reads only the original files. Steps 2-4 read the converted Parquet, so run the
pipeline (run_pipeline.py run --scope all) before them.
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STEPS = {
    "profiling": "step1_profiling",
    "investigations": "step2_investigations",
    "keys": "step3_keys",
    "diagram": "step4_diagram",
}
ORDER = {"step3_keys": ["verify_keys.py", "summarize_keys.py"]}  # the summary reads what verify writes
SLOW = {"p06_witsml_curve_census.py"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--step", action="append", choices=list(STEPS), help="Run only these steps; repeatable.")
    ap.add_argument("--skip-slow", action="store_true")
    args = ap.parse_args()
    failed = 0
    for name, folder in STEPS.items():
        if args.step and name not in args.step:
            continue
        out_dir = HERE / "results" / name
        out_dir.mkdir(parents=True, exist_ok=True)
        scripts = ORDER.get(folder) or sorted(p.name for p in (HERE / folder).glob("*.py"))
        for script in scripts:
            if args.skip_slow and script in SLOW:
                print(f"skip   {folder}/{script}")
                continue
            t0 = time.time()
            log = out_dir / (Path(script).stem + ".txt")
            with open(log, "w", encoding="utf-8") as f:
                code = subprocess.run([sys.executable, "-X", "utf8", str(HERE / folder / script)], cwd=HERE, stdout=f, stderr=subprocess.STDOUT).returncode
            failed += code != 0
            print(f"{'ok' if code == 0 else 'FAILED':6s} {folder}/{script}  {time.time() - t0:.0f}s  -> {log.relative_to(HERE)}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
