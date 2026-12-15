"""Convert the OilGasDemo source files to Parquet. Rerunning resumes; completed unchanged tasks are skipped.

    python run_pipeline.py run --scope core
    python run_pipeline.py run --scope all
    python run_pipeline.py status
"""
from __future__ import annotations

import argparse
import glob
import multiprocessing as mp
import os
import sys
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait

import psutil

from oilgas import parsers_csv, parsers_docs, parsers_hfts, parsers_xlsx, parsers_xml
from oilgas.common import Ctx, Sink, load_config, long_path
from oilgas.manifest import Manifest
from oilgas.planner import CORE, build_tasks, fingerprint, scan
from oilgas.schemas import PARSER_VERSIONS

PARSERS = {"fracfocus": parsers_csv.run_fracfocus, "nlog": parsers_csv.run_nlog, "nlog_compare": parsers_csv.run_nlog_compare, "volve_production": parsers_xlsx.run_volve_production, "rig_telemetry": parsers_xlsx.run_rig_telemetry, "rig_compare": parsers_xlsx.run_rig_compare, "ddr": parsers_xml.run_ddr, "witsml_meta": parsers_xml.run_witsml_meta, "witsml_logs": parsers_xml.run_witsml_logs, "las": parsers_hfts.run_las, "hfts_survey": parsers_hfts.run_hfts_survey, "frac_map": parsers_hfts.run_frac_map, "rock_props": parsers_hfts.run_rock_props, "fiber_meta": parsers_hfts.run_fiber_meta, "fiber_samples": parsers_hfts.run_fiber_samples, "documents": parsers_docs.run_documents, "attribution": parsers_docs.run_attribution}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def execute(task, cfg, prior):
    """Run one task in a worker. All output is promoted atomically, or not at all."""
    sink = Sink(cfg["output_root"], task["task_id"])
    ctx = Ctx(cfg, sink)
    ctx.failed = []
    started = time.time()
    try:
        PARSERS[task["parser"]](task, ctx)
        ctx.finish()
        return {"task_id": task["task_id"], "status": "complete", "started": started, "outputs": sink.commit(prior), "failed_files": ctx.failed, "error": None}
    except BaseException as e:  # a worker must always report back and clean up its temporary output
        sink.abort()
        if isinstance(e, KeyboardInterrupt):
            raise
        return {"task_id": task["task_id"], "status": "failed", "started": started, "outputs": [], "failed_files": list(task["files"]), "error": traceback.format_exc()[-3000:]}


def _pipeline_rss(procs):
    total = 0
    for p in procs:
        try:
            total += p.memory_info().rss
        except psutil.Error:
            pass
    return total / 1024 / 1024


def plan(cfg, manifest, workers):
    t0 = time.time()
    files = scan(cfg["source_root"])
    hashed = fingerprint(files, manifest.known_files(), cfg["source_root"], workers, log)
    tasks, files = build_tasks(files, cfg)
    manifest.save_files(files)
    log(f"discovered {len(files)} files ({sum(f['size_bytes'] for f in files) / 1e9:.2f} GB); hashed {hashed} new or changed; {len(tasks)} tasks; {time.time() - t0:.0f}s")
    return tasks


def run(args, cfg):
    workers = args.workers or cfg["run"]["workers"]
    budget = cfg["run"]["memory_budget_mb"]
    min_free = cfg["run"]["min_free_system_mb"]
    manifest = Manifest(cfg["output_root"])
    for tmp in glob.glob(os.path.join(glob.escape(long_path(cfg["output_root"])), "parquet", "*", "*", "*.tmp")):
        os.remove(tmp)
    tasks = plan(cfg, manifest, cfg["run"].get("hash_workers", 2))
    selected = [t for t in tasks if (args.scope == "all" or t["parser"] in CORE) and (not args.parser or t["parser"] in args.parser)]
    if args.limit:
        selected = selected[: args.limit]
    pending = []
    for t in selected:
        prev = manifest.task(t["task_id"])
        if prev and prev["status"] == "complete" and prev["fingerprint"] == t["fingerprint"] and all(os.path.exists(long_path(os.path.join(cfg["output_root"], o))) for o in manifest.outputs_of(t["task_id"])):
            continue
        pending.append(t)
    log(f"selected {len(selected)} tasks; {len(selected) - len(pending)} already complete; {len(pending)} to run with {workers} workers")
    run_id = manifest.start_run(args.scope, workers, budget)
    me = psutil.Process()
    peak, floor, ran, failed = 0.0, 1e12, 0, 0
    queue = list(pending)
    active = {}
    last_note = time.time()
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn"), max_tasks_per_child=25) as ex:
        while queue or active:
            procs = [me] + me.children(recursive=True)
            rss, free = _pipeline_rss(procs), psutil.virtual_memory().available / 1024 / 1024
            peak, floor = max(peak, rss), min(floor, free)
            while queue and len(active) < workers and (not active or (rss < budget and free > min_free)):
                t = queue.pop(0)
                active[ex.submit(execute, {k: v for k, v in t.items() if k != "members"}, cfg, manifest.outputs_of(t["task_id"]))] = t
            done, _ = wait(active, timeout=5, return_when=FIRST_COMPLETED)
            for fut in done:
                t = active.pop(fut)
                try:
                    r = fut.result()
                except Exception as e:  # a killed worker should fail its task, not the run
                    r = {"status": "failed", "started": time.time(), "outputs": [], "failed_files": list(t["files"]), "error": f"worker lost: {e!r}"}
                manifest.record_task(t, r["status"], r["started"], r["outputs"], r["failed_files"], r["error"], PARSER_VERSIONS[t["parser"]])
                ran += 1
                failed += r["status"] != "complete"
                note = r["error"].strip().splitlines()[-1] if r["error"] else ""
                log(f"[{ran}/{len(pending)}] {r['status']:8s} {t['task_id'][:70]} rows={sum(o['n_rows'] for o in r['outputs'])} {time.time() - r['started']:.0f}s {note}")
            if time.time() - last_note > 60:
                last_note = time.time()
                log(f"progress: {ran}/{len(pending)} done, {len(active)} active, pipeline RSS {rss:.0f} MB, system free {free:.0f} MB")
    floor = floor if floor < 1e12 else 0
    manifest.finish_run(run_id, ran, failed, peak, floor)
    log(f"run finished: {ran} tasks, {failed} failed, peak pipeline RSS {peak:.0f} MB, lowest system free {floor:.0f} MB")
    return 1 if failed else 0


def status(cfg):
    m = Manifest(cfg["output_root"])
    print("tasks by parser and status:")
    for r in m.db.execute("SELECT parser,status,COUNT(*) n,ROUND(SUM(finished_at-started_at)) sec FROM task GROUP BY 1,2 ORDER BY 1,2"):
        print(f"  {r['parser']:18s} {r['status']:10s} {r['n']:6d} {r['sec']:8.0f}s")
    print("rows and bytes by table:")
    for r in m.db.execute("SELECT table_fq,SUM(n_rows) n,SUM(size_bytes) b,COUNT(*) f FROM output_file GROUP BY 1 ORDER BY 1"):
        print(f"  {r['table_fq']:42s} {r['n']:>15,d} rows {r['b'] / 1e6:10.1f} MB {r['f']:5d} files")
    bad = m.db.execute("SELECT task_id,error FROM task WHERE status='failed'").fetchall()
    for r in bad:
        print("FAILED", r["task_id"], (r["error"] or "").strip().splitlines()[-1:] )
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--scope", choices=["core", "all"], default="all")
    r.add_argument("--parser", action="append", help="Limit to one parser; repeatable.")
    r.add_argument("--limit", type=int, help="Run only the first N selected tasks.")
    r.add_argument("--workers", type=int)
    sub.add_parser("status")
    args = ap.parse_args()
    cfg = load_config(args.config)
    return run(args, cfg) if args.cmd == "run" else status(cfg)


if __name__ == "__main__":
    sys.exit(main())
