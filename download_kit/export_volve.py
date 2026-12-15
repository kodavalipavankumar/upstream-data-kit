#!/usr/bin/env python3
"""Copy a user-authorized Databricks volume directory to local storage.

This helper is conditional: it does not establish that the current Volve
Marketplace listing exposes original files in a volume. Obtain the real volume
path from your authorized listing before using it. No data paths are guessed.
Requires Python 3.10+ and the current Databricks CLI, authenticated separately.

Official command reference:
https://docs.databricks.com/aws/en/dev-tools/cli/reference/fs-commands
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Sequence


RECEIPT_NAME = "_volve_export_receipt.json"
CLI_GUIDE = "https://docs.databricks.com/aws/en/dev-tools/cli/reference/fs-commands"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def volume_path(value: str) -> str:
    """Validate a real, absolute Unity Catalog volume path, not its existence."""
    prefix = "dbfs:/Volumes/"
    if not value.startswith(prefix):
        raise argparse.ArgumentTypeError(
            "--source must start with dbfs:/Volumes/ and include the actual "
            "catalog, schema, and volume names from your authorized listing."
        )
    if any(character in value for character in "\\?#<>\r\n\x00"):
        raise argparse.ArgumentTypeError(
            "--source contains a forbidden character or an unreplaced placeholder. "
            "Use the plain dbfs:/Volumes/... path, not a URL or signed link."
        )
    relative = value[len(prefix):].rstrip("/")
    parts = relative.split("/")
    if len(parts) < 3 or any(
        not part.strip() or part in (".", "..") for part in parts
    ):
        raise argparse.ArgumentTypeError(
            "--source must contain catalog/schema/volume and optional subfolders; "
            "empty, '.' and '..' path segments are not allowed."
        )
    return prefix + "/".join(parts)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Export an accessible Volve directory from a real Databricks Unity "
            "Catalog volume. The Marketplace listing must actually expose that "
            "volume; this script cannot download original files from table-only "
            "shares or grant access."
        ),
        epilog=(
            "First authenticate the current Databricks CLI with your workspace. "
            "Use --list to check the actual path, then choose a new empty local "
            "output directory. No credentials are requested or stored by this "
            "script. Official CLI reference: " + CLI_GUIDE
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--source", required=True, type=volume_path,
        help="Actual dbfs:/Volumes/catalog/schema/volume/optional-folder path",
    )
    parser.add_argument(
        "--out", type=Path,
        help="Local destination directory; required unless --list is used",
    )
    parser.add_argument(
        "--profile",
        help="Existing authenticated Databricks CLI profile, for example volve-demo",
    )
    parser.add_argument(
        "--list", action="store_true",
        help="List the remote directory with sizes and dates; do not copy files",
    )
    parser.add_argument(
        "--overwrite", action="store_true",
        help=(
            "Explicitly allow copies into an existing nonempty destination and "
            "overwrite matching local files; unrelated local files are retained"
        ),
    )
    return parser


def cli_arguments(executable: str, arguments: Sequence[str], profile: str | None) -> list[str]:
    command = [executable, *arguments]
    if profile:
        command.extend(["--profile", profile])
    return command


def explain_cli_error(action: str, code: int) -> None:
    print(
        f"Databricks {action} failed (exit {code}). Check the CLI message above, "
        "your workspace login/profile, volume permissions, and the exact source "
        "path from the Marketplace listing. This helper does not bypass access "
        "controls. If the listing exposes only tables, obtain the original files "
        "through the provider's instructions instead.",
        file=sys.stderr,
    )


def inventory(directory: Path) -> dict:
    """Record sizes without reading large file bodies or following symlinks."""
    files = []
    skipped_links = []
    for root, dirs, names in os.walk(directory, followlinks=False):
        root_path = Path(root)
        for name in list(dirs):
            item = root_path / name
            if item.is_symlink():
                skipped_links.append(item.relative_to(directory).as_posix())
                dirs.remove(name)
        for name in names:
            item = root_path / name
            relative = item.relative_to(directory).as_posix()
            if relative == RECEIPT_NAME:
                continue
            if item.is_symlink():
                skipped_links.append(relative)
                continue
            if item.is_file():
                files.append({"path": relative, "bytes": item.stat().st_size})
    files.sort(key=lambda entry: entry["path"])
    return {
        "file_count": len(files),
        "total_bytes": sum(entry["bytes"] for entry in files),
        "files": files,
        "skipped_symlinks": sorted(skipped_links),
    }


def save_receipt(directory: Path, receipt: dict) -> None:
    destination = directory / RECEIPT_NAME
    if destination.is_symlink():
        raise OSError(f"Refusing to overwrite receipt symlink: {destination}")
    temporary = destination.with_name(destination.name + ".tmp")
    if temporary.exists() or temporary.is_symlink():
        raise OSError(f"Receipt temporary path already exists: {temporary}")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, destination)
    finally:
        if temporary.exists() and not temporary.is_symlink():
            temporary.unlink()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    if not arguments.list and arguments.out is None:
        parser.error("--out is required for a download; --list works without it")
    if arguments.profile is not None and (
        not arguments.profile.strip() or any(c in arguments.profile for c in "\r\n\x00")
    ):
        parser.error("--profile must be a nonempty existing CLI profile name")
    executable = shutil.which("databricks")
    if executable is None:
        print(
            "The Databricks CLI was not found on PATH. Install the current CLI, "
            "authenticate to your workspace, then rerun this helper. See " + CLI_GUIDE,
            file=sys.stderr,
        )
        return 2
    if arguments.list:
        command = cli_arguments(
            executable, ["fs", "ls", arguments.source, "--long"], arguments.profile
        )
        try:
            result = subprocess.run(command, check=False, shell=False)
        except OSError as error:
            print(f"Could not run the Databricks CLI: {error}", file=sys.stderr)
            return 2
        if result.returncode:
            explain_cli_error("listing", result.returncode)
            return result.returncode if 0 < result.returncode < 126 else 1
        return 0

    destination = arguments.out.expanduser().absolute()
    try:
        if destination.is_symlink():
            raise OSError("The destination itself must not be a symlink.")
        if destination.exists():
            if not destination.is_dir():
                raise OSError("The destination already exists and is not a directory.")
            if any(destination.iterdir()) and not arguments.overwrite:
                raise OSError(
                    "The destination is not empty. Choose a new directory, or use "
                    "--overwrite only when replacing matching local files is intended."
                )
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"Cannot use output directory: {error}", file=sys.stderr)
        return 2

    # Validate the source and authentication before starting a recursive copy.
    listing = cli_arguments(
        executable, ["fs", "ls", arguments.source, "--long"], arguments.profile
    )
    try:
        listed = subprocess.run(listing, check=False, shell=False)
    except OSError as error:
        print(f"Could not run the Databricks CLI: {error}", file=sys.stderr)
        return 2
    if listed.returncode:
        explain_cli_error("listing", listed.returncode)
        return listed.returncode if 0 < listed.returncode < 126 else 1

    copy_arguments = ["fs", "cp", arguments.source, str(destination), "--recursive"]
    if arguments.overwrite:
        copy_arguments.append("--overwrite")
    command = cli_arguments(executable, copy_arguments, arguments.profile)
    started = utc_now()
    print(f"Copying the selected directory to {destination}", flush=True)
    try:
        copied = subprocess.run(command, check=False, shell=False)
        exit_code = copied.returncode
    except KeyboardInterrupt:
        print("Copy interrupted. Partial local files are retained.", file=sys.stderr)
        exit_code = 130
    except OSError as error:
        print(f"Could not run the copy: {error}", file=sys.stderr)
        exit_code = 1

    receipt = {
        "source": arguments.source,
        "profile": arguments.profile,
        "destination": str(destination),
        "started_utc": started,
        "finished_utc": utc_now(),
        "status": "complete" if exit_code == 0 else "incomplete",
        "cli_exit_code": exit_code,
        "overwrite_requested": arguments.overwrite,
        "inventory_note": (
            "Inventory records the destination after the command, without content "
            "hashes. When --overwrite is used, it can include pre-existing files."
        ),
        "scope_note": (
            "Source path was supplied by the user. Its relationship to the Volve "
            "Marketplace listing and the completeness of source coverage were not "
            "independently verified by this helper."
        ),
    }
    try:
        receipt.update(inventory(destination))
        save_receipt(destination, receipt)
    except OSError as error:
        print(f"Could not save the export receipt: {error}", file=sys.stderr)
        if exit_code == 0:
            return 1
    if exit_code:
        if exit_code != 130:
            explain_cli_error("copy", exit_code)
        print(
            "Partial files are retained. Resolve the CLI error, then use a new "
            "output directory, or explicitly rerun with --overwrite. The CLI copy "
            "is not advertised as a byte-resumable transfer.",
            file=sys.stderr,
        )
        return exit_code if 0 < exit_code < 256 else 1
    print(
        f"Finished: {receipt.get('file_count', 0)} files, "
        f"{receipt.get('total_bytes', 0):,} bytes. "
        f"Receipt: {destination / RECEIPT_NAME}"
    )
    return 0


if __name__ == "__main__":
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 or newer is required.")
    raise SystemExit(main())
