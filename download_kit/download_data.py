#!/usr/bin/env python3
"""Download and register real upstream field datasets, without third-party packages.

Python 3.10+. Run ``python download_data.py --help``. Dataset terms belong to
the publishers; this utility does not grant access to restricted resources.
"""
from __future__ import annotations

import argparse
import codecs
import csv
import getpass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from datetime import datetime, timezone
import uuid

from download_core import download_file, extract_archive

HERE = Path(__file__).resolve().parent
CATALOG = HERE / "catalog.json"
PROFILES = {
    "starter": ["nlog", "ut-gom2"],
    "completions": ["fracfocus", "hfts2-field"],
    "all-direct": ["nlog", "ut-gom2", "fracfocus", "hfts2-field"],
}
BLOCK_SIZE = 1024 * 1024


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + ".", suffix=".tmp", delete=False) as f:
        temp = Path(f.name)
        json.dump(value, f, indent=2, ensure_ascii=False)
        f.write("\n")
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def load_catalog() -> dict:
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    return {item["id"]: item for item in data["datasets"]}


def human_size(value: int | None) -> str:
    if value is None:
        return "size not published"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def safe_name(name: str) -> str:
    # Keep one portable file component; the downloader separately checks paths.
    if (not name or name in {".", ".."} or name != Path(name).name
            or any(c in name for c in '/\\:\x00<>"|?*')
            or name.endswith((" ", "."))):
        raise ValueError(f"Not a portable filename: {name!r}")
    stem = name.split(".")[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)],
                *[f"LPT{i}" for i in range(1, 10)]}:
        raise ValueError(f"Reserved Windows filename: {name!r}")
    return name


def select(args: argparse.Namespace, catalog: dict) -> list[dict]:
    ids = list(PROFILES.get(getattr(args, "profile", None), []))
    ids.extend(getattr(args, "dataset", None) or [])
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise ValueError("Choose --dataset ID (repeatable) or --profile starter/completions/all-direct.")
    unknown = [name for name in ids if name not in catalog]
    if unknown:
        raise ValueError(f"Unknown datasets: {', '.join(unknown)}. Run the list command.")
    return [catalog[name] for name in ids]


def is_archive(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz"))


def archive_stem(path: Path) -> str:
    for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".zip", ".tar", ".tgz"):
        if path.name.lower().endswith(suffix):
            return path.name[:-len(suffix)]
    raise ValueError(f"Not a supported archive: {path.name}")


def do_extract(path: Path, dataset: str, out: Path, args: argparse.Namespace) -> dict:
    target = out / "extracted" / dataset / archive_stem(path)
    print(f"  Extracting {path.name} -> {target}", flush=True)
    return extract_archive(path, target, max_bytes=int(args.max_extract_gb * 1024**3),
                           force=getattr(args, "force", False))


def command_list(catalog: dict) -> int:
    for item in catalog.values():
        access = "scripted download" if item.get("files") else "login/manual acquisition"
        print(f"{item['id']:16} {item['title']}\n  {access}; {item['scope']}")
    print("\nProfiles:")
    for name, datasets in PROFILES.items():
        print(f"  {name}: {', '.join(datasets)}")
    print("\nFracFocus is opt-in; starter does not download your existing ZIP again.")
    print("FORGE is geothermal and is only selected explicitly with --dataset forge56.")
    return 0


def print_plan(items: list[dict], out: Path) -> None:
    known = 0
    unknown = 0
    for item in items:
        print(f"\n{item['id']}: {item['title']}\n  {item['scope']}\n  Source: {item['landing_url']}")
        print(f"  Access: {item['access_note']}")
        print(f"  Reuse: {item['reuse_note']}")
        files = item.get("files", [])
        if not files:
            print(f"  Instructions: {item['guide']}")
        for file in files:
            destination = out / "raw" / item["id"] / safe_name(file["name"])
            size = file.get("expected_size")
            known += size or 0
            unknown += size is None
            hint = f"; publisher approx {file['size_label']}" if size is None and file.get("size_label") else ""
            status = "; present, will verify" if destination.exists() else ""
            print(f"  - {file['name']} ({human_size(size)}{hint}{status})")
    root = out
    while not root.exists():
        root = root.parent
    print(f"\nDestination: {out}")
    print(f"Known download bytes: {human_size(known)}; {unknown} file(s) with no pinned byte count.")
    print(f"Available disk: {human_size(shutil.disk_usage(root).free)}")
    print("Allow additional space for extracted files. The plan makes no network requests.")


def command_download(args: argparse.Namespace, catalog: dict) -> int:
    out = Path(args.out).expanduser().resolve()
    items = select(args, catalog)
    print_plan(items, out)
    results: list[dict] = []
    failures = 0
    manuals = 0
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "metadata" / "catalog_snapshot.json", json.loads(CATALOG.read_text(encoding="utf-8")))
    for item in items:
        if not item.get("files"):
            manuals += 1
            results.append({"dataset": item["id"], "status": "manual_acquisition_required", "guide": item["guide"]})
            continue
        for file in item["files"]:
            path = out / "raw" / item["id"] / safe_name(file["name"])
            print(f"\nDownloading {item['id']}/{path.name}", flush=True)
            try:
                receipt = download_file(
                    file["url"], path, expected_size=file.get("expected_size"),
                    expected_md5=file.get("expected_md5"), expected_sha256=file.get("expected_sha256"),
                    timeout=args.timeout, retries=args.retries,
                    max_bytes=int(args.max_download_gb * 1024**3), force=args.force,
                )
                record = {"dataset": item["id"], "status": "complete", "path": str(path),
                          "source_landing_url": item["landing_url"], "receipt": receipt}
                if args.extract and is_archive(path):
                    record["extraction"] = do_extract(path, item["id"], out, args)
                results.append(record)
            except Exception as exc:
                failures += 1
                print(f"  FAILED: {exc}", file=sys.stderr, flush=True)
                results.append({"dataset": item["id"], "name": file["name"], "status": "failed", "error": str(exc)})
    report = out / "metadata" / f"download_run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}.json"
    write_json(report, {"at": utc_now(), "results": results, "failed": failures,
                        "manual_acquisition_required": manuals})
    print(f"\nRun report: {report}")
    print(f"Completed: {len(results) - failures - manuals}; failed: {failures}; manual: {manuals}")
    if failures:
        print("Rerun the same command after resolving the error; supported downloads resume.")
    return 1 if failures else (2 if manuals else 0)


def hash_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(BLOCK_SIZE), b""):
            digest.update(block)
            count += len(block)
    return count, digest.hexdigest()


def command_register(args: argparse.Namespace, catalog: dict) -> int:
    if args.dataset not in catalog:
        raise ValueError("Unknown dataset ID. Run list.")
    path = Path(args.file).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("--file must identify an existing regular file.")
    out = Path(args.out).expanduser().resolve()
    print(f"Registering existing file without copying or moving it: {path}", flush=True)
    before = path.stat()
    size, sha256 = hash_file(path)
    after = path.stat()
    if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns or size != after.st_size:
        raise ValueError("The file changed while being hashed. Wait for its download to finish and retry.")
    token = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
    receipt = out / "metadata" / "registered" / f"{args.dataset}_{token}.json"
    data = {"dataset": args.dataset, "local_path": str(path), "name": path.name,
            "size_bytes": size, "sha256": sha256, "registered_at": utc_now(),
            "publisher_hash_verified": False,
            "source_landing_url": catalog[args.dataset]["landing_url"],
            "provenance_note": "User-provided local file. Registration does not independently verify the download source."}
    write_json(receipt, data)
    if args.extract:
        if not is_archive(path):
            raise ValueError("Registration succeeded, but --extract requires a ZIP/TAR archive.")
        do_extract(path, args.dataset, out, args)
    print(f"Registered {human_size(size)}. SHA-256: {sha256}\nRecord: {receipt}")
    return 0


def registered_files(out: Path) -> list[dict]:
    result = []
    for path in sorted((out / "metadata" / "registered").glob("*.json")):
        try:
            result.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Invalid registration record {path}: {exc}") from exc
    return result


def command_extract(args: argparse.Namespace, catalog: dict) -> int:
    out = Path(args.out).expanduser().resolve()
    ids = {item["id"] for item in select(args, catalog)}
    archives: list[tuple[str, Path, dict | None]] = []
    for dataset in sorted(ids):
        raw = out / "raw" / dataset
        if raw.exists():
            archives.extend((dataset, p, None) for p in sorted(raw.iterdir()) if p.is_file() and is_archive(p))
    for entry in registered_files(out):
        if entry["dataset"] in ids and is_archive(Path(entry["local_path"])):
            archives.append((entry["dataset"], Path(entry["local_path"]), entry))
    if not archives:
        raise ValueError("No downloaded or registered archives found for this selection.")
    failed = 0
    seen = set()
    for dataset, path, registration in archives:
        key = (dataset, str(path.resolve()))
        if key in seen:
            continue
        seen.add(key)
        try:
            if registration is not None:
                size, sha256 = hash_file(path)
                if size != registration["size_bytes"] or sha256 != registration["sha256"]:
                    raise ValueError("Registered archive changed. Run register again before extracting it.")
            do_extract(path, dataset, out, args)
        except Exception as exc:
            failed += 1
            print(f"FAILED {path.name}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def csv_header(path: Path, limit: int = 65536) -> dict:
    # Inspect only a bounded prefix. This is a header preview, never a row count.
    with path.open("rb") as stream:
        blob = stream.read(limit)
    encoding = "utf-8-sig"
    if blob.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    try:
        # A bounded prefix can end halfway through a valid code point in a data
        # row. Do not misclassify the whole file because that tail is incomplete.
        text = codecs.getincrementaldecoder(encoding)(errors="strict").decode(blob, final=False)
    except UnicodeDecodeError:
        encoding = "cp1252"
        text = blob.decode(encoding, errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text, delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    try:
        row = next(csv.reader(text.splitlines(), dialect=dialect), [])
        return {"encoding_guess": encoding, "delimiter_guess": dialect.delimiter,
                "header_preview": row, "preview_bytes_limit": limit,
                "warning": "First record preview only; may be a preamble or truncated. Column names are not validated."}
    except csv.Error as exc:
        return {"header_error": str(exc)}


def command_inventory(args: argparse.Namespace, catalog: dict) -> int:
    out = Path(args.out).expanduser().resolve()
    records = []
    for layer in ("raw", "extracted"):
        root = out / layer
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if (not path.is_file() or path.is_symlink()
                    or path.name == ".extraction_receipt.json"
                    or path.name.endswith((".part", ".part.json", ".receipt.json"))):
                continue
            rel = path.relative_to(root)
            if len(rel.parts) < 2 or rel.parts[0] not in catalog:
                continue
            record = {"dataset": rel.parts[0], "layer": layer,
                      "path": str(path), "relative_path": str(path.relative_to(out)),
                      "size_bytes": path.stat().st_size, "extension": path.suffix.lower(),
                      "row_count": None}
            if args.csv_headers and path.suffix.lower() in {".csv", ".tsv"}:
                record.update(csv_header(path))
            records.append(record)
    for item in registered_files(out):
        path = Path(item["local_path"])
        record = {"dataset": item["dataset"], "layer": "registered_external",
                  "path": str(path), "size_bytes": item["size_bytes"],
                  "sha256_at_registration": item["sha256"], "exists": path.exists(), "row_count": None}
        if args.csv_headers and path.is_file() and path.suffix.lower() in {".csv", ".tsv"}:
            record.update(csv_header(path))
        records.append(record)
    target = out / "metadata" / "inventory.json"
    write_json(target, {"created_at": utc_now(), "files": records,
                        "note": "Metadata and optional bounded CSV header previews; no full row counts or Snowflake load."})
    print(f"Inventoried {len(records)} file(s): {target}")
    return 0


def command_edx(args: argparse.Namespace) -> int:
    # This route is documented in NETL-owned code. The user supplies the actual
    # authorized resource ID, never an invented UUID or dataset slug.
    resource_id = str(uuid.UUID(args.resource_id))
    name = safe_name(args.name)
    key = os.environ.get("EDX_API_KEY")
    if not key:
        key = getpass.getpass("EDX API key (input hidden; never saved): ").strip()
    if not key:
        raise ValueError("An EDX API key is required for this authenticated command.")
    url = f"https://edx.netl.doe.gov/resource/{resource_id}/download"
    out = Path(args.out).expanduser().resolve()
    path = out / "raw" / "hfts2-edx" / name
    download_file(url, path, headers={"Authorization": key},
                  expected_sha256=args.sha256, timeout=args.timeout,
                  retries=args.retries, max_bytes=int(args.max_download_gb * 1024**3), force=args.force)
    if args.extract:
        if not is_archive(path):
            raise ValueError("Downloaded successfully; --extract requires a ZIP/TAR filename.")
        do_extract(path, "hfts2-edx", out, args)
    print(f"Downloaded EDX resource to {path}")
    print(f"Receipt recorded beside the file. Resource ID: {resource_id}")
    return 0


def positive_float(text: str) -> float:
    value = float(text)
    if value <= 0 or not value < float("inf"):
        raise argparse.ArgumentTypeError("Must be a finite number greater than zero.")
    return value


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List sources and access limitations.")
    for name in ("plan", "download", "extract"):
        s = sub.add_parser(name)
        s.add_argument("--dataset", action="append", help="Dataset ID; repeat to select several.")
        s.add_argument("--profile", choices=PROFILES)
        s.add_argument("--out", default="oilgas_data")
        if name != "plan":
            s.add_argument("--max-extract-gb", type=positive_float, default=100.0)
            s.add_argument("--force", action="store_true", help="Explicitly replace managed outputs; use only when needed.")
        if name == "download":
            s.add_argument("--extract", action="store_true")
            add_network_args(s)
    s = sub.add_parser("register", help="Register an already downloaded local file without copying it.")
    s.add_argument("--dataset", required=True)
    s.add_argument("--file", required=True)
    s.add_argument("--out", default="oilgas_data")
    s.add_argument("--extract", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--max-extract-gb", type=positive_float, default=100.0)
    s = sub.add_parser("inventory", help="Write file inventory and optional bounded CSV header previews.")
    s.add_argument("--out", default="oilgas_data")
    s.add_argument("--csv-headers", action="store_true")
    s = sub.add_parser("edx-resource", help="Download a user-authorized EDX resource ID using an API key.")
    s.add_argument("--resource-id", required=True, help="Actual file resource UUID from EDX; not a dataset name.")
    s.add_argument("--name", required=True, help="Local filename, including the correct extension.")
    s.add_argument("--out", default="oilgas_data")
    s.add_argument("--sha256", help="Publisher SHA-256 if provided.")
    s.add_argument("--extract", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--max-extract-gb", type=positive_float, default=100.0)
    add_network_args(s)
    return p


def add_network_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--timeout", type=positive_float, default=60.0, help="Socket timeout in seconds.")
    p.add_argument("--retries", type=int, default=3, help="Retry transient failures; does not bypass access denials.")
    p.add_argument("--max-download-gb", type=positive_float, default=20.0,
                   help="Per-file download limit in GiB; raise explicitly for large authorized resources.")


def main() -> int:
    args = parser().parse_args()
    if getattr(args, "retries", 0) < 0:
        raise ValueError("--retries cannot be negative.")
    catalog = load_catalog()
    if args.command == "list":
        return command_list(catalog)
    if args.command == "plan":
        print_plan(select(args, catalog), Path(args.out).expanduser().resolve())
        return 0
    if args.command == "download":
        return command_download(args, catalog)
    if args.command == "register":
        return command_register(args, catalog)
    if args.command == "extract":
        return command_extract(args, catalog)
    if args.command == "inventory":
        return command_inventory(args, catalog)
    if args.command == "edx-resource":
        return command_edx(args)
    raise AssertionError("unknown command")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Rerun the same command to resume supported downloads.", file=sys.stderr)
        raise SystemExit(130)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
