"""Streaming, resumable public-data downloads and conservative archive extraction.

Python 3.10+, standard library only. Network access uses the process's normal
proxy and certificate settings. This module does not bypass access controls.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile


CHUNK_SIZE = 1024 * 1024
_EXTRACTION_RECEIPT = ".extraction_receipt.json"
_TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
_SECRET_HEADER_NAMES = {"authorization", "cookie", "proxy-authorization", "x-api-key", "x-auth-token"}
_SECRET_QUERY = re.compile(r"token|secret|password|credential|signature|api.?key|^sig$|^key$|^auth$", re.I)
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")


class DownloadError(RuntimeError):
    """A download could not be completed or safely validated."""


class ExtractionError(RuntimeError):
    """An archive could not be safely extracted."""


class _RetryableDownload(DownloadError):
    pass


class _RestartDownload(DownloadError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _url_display(url: str) -> str:
    """Keep provenance useful without recording signed-URL credentials."""
    p = urlsplit(url)
    host = p.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if p.port:
        host += f":{p.port}"
    query = urlencode([(k, "[REDACTED]" if _SECRET_QUERY.search(k) else v)
                       for k, v in parse_qsl(p.query, keep_blank_values=True)])
    return urlunsplit((p.scheme, host, p.path, query, ""))


def _url_identity(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _write_json(path: Path, value: dict) -> None:
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _read_json(path: Path) -> dict | None:
    try:
        with path.open(encoding="utf-8") as stream:
            result = json.load(stream)
        return result if isinstance(result, dict) else None
    except (OSError, ValueError):
        return None


def _hashes(path: Path) -> dict:
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return {"bytes": size, "sha256": sha.hexdigest(), "md5": md5.hexdigest()}


def _require_regular_or_missing(path: Path, error_class: type[RuntimeError]) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise error_class(f"Expected a regular file, refusing to write: {path}")


def _check_space(parent: Path, wanted: int, error_class: type[RuntimeError]) -> None:
    free = shutil.disk_usage(parent).free
    if wanted + CHUNK_SIZE > free:
        raise error_class(f"Insufficient disk space: need at least {wanted:,} more bytes; {free:,} bytes free.")


def _digest_matches(details: dict, expected_size: int | None,
                    expected_md5: str | None, expected_sha256: str | None) -> bool:
    return ((expected_size is None or details["bytes"] == expected_size)
            and (expected_md5 is None or details["md5"] == expected_md5.lower())
            and (expected_sha256 is None or details["sha256"] == expected_sha256.lower()))


def _validator(metadata: dict) -> str | None:
    etag = metadata.get("etag")
    if isinstance(etag, str) and etag and not etag.startswith("W/"):
        return etag
    modified = metadata.get("last_modified")
    return modified if isinstance(modified, str) and modified else None


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if new.scheme not in ("http", "https"):
            raise DownloadError("Refusing a redirect to a non-HTTP URL.")
        if old.scheme == "https" and new.scheme != "https":
            raise DownloadError("Refusing an HTTPS-to-HTTP redirect.")
        if new.username or new.password:
            raise DownloadError("Refusing credentials embedded in a redirect URL.")
        result = super().redirect_request(req, fp, code, msg, headers, newurl)
        if result is not None and (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            for mapping in (result.headers, result.unredirected_hdrs):
                for key in list(mapping):
                    if key.lower() in _SECRET_HEADER_NAMES:
                        del mapping[key]
        return result


def _response_is_error(content_type: str, prefix: bytes, destination: Path) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    probe = prefix[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if mime in ("text/html", "application/xhtml+xml"):
        return True
    if probe.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
        return True
    if mime in ("application/json", "application/problem+json") and destination.suffix.lower() not in (".json", ".jsonl", ".ndjson"):
        return True
    return False


def _validate_download_shape(path: Path, destination: Path) -> None:
    suffix = destination.name.lower()
    if suffix.endswith(".zip") and not zipfile.is_zipfile(path):
        raise DownloadError("Downloaded content is not a ZIP archive; the partial file was retained for inspection.")
    if suffix.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        try:
            with tarfile.open(path, mode="r:*"):
                pass
        except (OSError, tarfile.TarError) as exc:
            raise DownloadError("Downloaded content is not a readable TAR archive.") from exc
    if suffix.endswith(".pdf"):
        with path.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                raise DownloadError("Downloaded content is not a PDF document.")


def download_file(url: str, destination: Path, *, expected_size: int | None = None,
                  expected_md5: str | None = None, expected_sha256: str | None = None,
                  timeout: float = 60, retries: int = 3, max_bytes: int | None = None,
                  force: bool = False, headers: dict | None = None) -> dict:
    """Download one file with resumable partials, validation and a JSON receipt.

    Existing files are reused only when a matching receipt validates, or a
    supplied publisher checksum validates. ``force`` explicitly allows replacing
    a conflicting existing destination; replacement happens after validation.
    ``retries=0`` makes one network attempt. Content is never loaded wholesale.
    Interrupted transfers retain complete chunks and their server validators.
    """
    destination = Path(destination).expanduser().absolute()
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise DownloadError("Only HTTP and HTTPS source URLs are supported.")
    if p.username or p.password:
        raise DownloadError("Use request headers rather than credentials embedded in a URL.")
    if timeout <= 0 or retries < 0:
        raise ValueError("timeout must be positive and retries must be non-negative")
    if expected_size is not None and expected_size < 0 or max_bytes is not None and max_bytes < 0:
        raise ValueError("Expected size and maximum size must be non-negative")
    for value, length, label in ((expected_md5, 32, "MD5"), (expected_sha256, 64, "SHA256")):
        if value is not None and not re.fullmatch(rf"[0-9a-fA-F]{{{length}}}", value):
            raise ValueError(f"Expected {label} must be a {length}-character hexadecimal digest")
    if max_bytes is not None and expected_size is not None and expected_size > max_bytes:
        raise DownloadError("Publisher file size exceeds the configured download limit.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    state_path = destination.with_name(destination.name + ".part.json")
    receipt_path = destination.with_name(destination.name + ".receipt.json")
    for candidate in (destination, part, state_path, receipt_path):
        _require_regular_or_missing(candidate, DownloadError)
    identity = _url_identity(url)
    if destination.exists():
        details = _hashes(destination)
        receipt = _read_json(receipt_path)
        receipt_ok = bool(receipt and receipt.get("source_identity") == identity
                          and receipt.get("sha256") == details["sha256"]
                          and receipt.get("bytes") == details["bytes"])
        publisher_ok = bool(expected_md5 or expected_sha256)
        if (receipt_ok or publisher_ok) and _digest_matches(details, expected_size, expected_md5, expected_sha256):
            if max_bytes is not None and details["bytes"] > max_bytes:
                raise DownloadError("Existing file exceeds the configured download limit.")
            if not receipt_ok:
                receipt = {"version": 1, "source_url": _url_display(url), "source_identity": identity,
                           "retrieved_at": None, "verified_at": _utc_now(),
                           "verification": "adopted existing file using publisher checksum", **details,
                           "destination": str(destination)}
                _write_json(receipt_path, receipt)
            return {**receipt, "status": "existing", "destination": str(destination)}
        if not force:
            raise DownloadError(f"Existing file does not have matching provenance/checksum: {destination}. Use force to explicitly replace it.")

    state = _read_json(state_path)
    if part.exists() and (not state or state.get("source_identity") != identity):
        if not force:
            raise DownloadError(f"Unrecognized partial file: {part}. Preserve/remove it separately or explicitly use force.")
        part.unlink()
        state_path.unlink(missing_ok=True)
        state = None
    if state and state.get("source_identity") != identity:
        state = None
    state = state or {"version": 1, "source_url": _url_display(url), "source_identity": identity}
    request_headers = {"User-Agent": "Morphus-Upstream-Data-Kit/1.0", "Accept": "*/*", "Accept-Encoding": "identity"}
    for key, value in (headers or {}).items():
        if key.lower() in {"range", "if-range", "accept-encoding", "host", "content-length"}:
            raise ValueError(f"Header {key} is managed by the downloader")
        if "\r" in str(value) or "\n" in str(value):
            raise ValueError("Request header values cannot contain newlines")
        request_headers[str(key)] = str(value)
    opener = build_opener(_SafeRedirect())
    failures = 0
    restarts = 0
    last_error: Exception | None = None
    while failures <= retries:
        offset = part.stat().st_size if part.exists() else 0
        # Without an HTTP validator, a partial cannot be safely matched to the
        # current server object. Restart our own recognized partial instead.
        if offset and not _validator(state):
            offset = 0
        these_headers = dict(request_headers)
        if offset:
            these_headers.update({"Range": f"bytes={offset}-", "If-Range": _validator(state)})
        delay = min(2 ** failures, 10)
        try:
            request = Request(url, headers=these_headers, method="GET")
            with opener.open(request, timeout=timeout) as response:
                status = response.getcode()
                if status not in (200, 206):
                    raise DownloadError(f"Unexpected HTTP {status} from {p.hostname}.")
                content_encoding = response.headers.get("Content-Encoding", "identity").lower().strip()
                if content_encoding not in ("", "identity"):
                    raise DownloadError("Server returned compressed HTTP content despite identity encoding; cannot safely resume.")
                etag = response.headers.get("ETag")
                modified = response.headers.get("Last-Modified")
                content_type = response.headers.get("Content-Type", "")
                length_value = response.headers.get("Content-Length")
                try:
                    content_length = int(length_value) if length_value is not None else None
                except ValueError as exc:
                    raise DownloadError("Server returned an invalid Content-Length.") from exc
                if content_length is not None and content_length < 0:
                    raise DownloadError("Server returned a negative Content-Length.")
                if status == 200:
                    offset = 0
                    total = content_length
                else:
                    match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
                    if not match:
                        raise DownloadError("Server returned a malformed Content-Range; refusing to append.")
                    start, end = int(match[1]), int(match[2])
                    total = None if match[3] == "*" else int(match[3])
                    if start != offset or end < start or total is not None and end >= total:
                        raise DownloadError("Server returned an inconsistent Content-Range; refusing to append.")
                    if content_length is not None and content_length != end - start + 1:
                        raise DownloadError("Content-Length disagrees with Content-Range; refusing to append.")
                    if offset and ((etag and state.get("etag") and etag != state["etag"])
                                   or (modified and state.get("last_modified") and modified != state["last_modified"])
                                   or (total is not None and state.get("total_bytes") is not None and total != state["total_bytes"])):
                        raise _RestartDownload("Server object changed; restarting without a range request.")
                if total is not None and expected_size is not None and total != expected_size:
                    raise DownloadError(f"Server size {total:,} differs from expected size {expected_size:,}.")
                target_total = total if total is not None else expected_size
                if target_total is not None:
                    if max_bytes is not None and target_total > max_bytes:
                        raise DownloadError("Server file size exceeds the configured download limit.")
                    _check_space(destination.parent, max(0, target_total - offset), DownloadError)
                prefix = response.read(min(CHUNK_SIZE, content_length) if content_length else CHUNK_SIZE)
                if _response_is_error(content_type, prefix, destination):
                    raise DownloadError(f"Server returned an HTML/login or JSON error response for {destination.name}; no completed data file was written.")
                state = {"version": 1, "source_url": _url_display(url), "source_identity": identity,
                         "etag": etag, "last_modified": modified, "total_bytes": total,
                         "content_type": content_type, "started_at": state.get("started_at", _utc_now()),
                         "updated_at": _utc_now()}
                # Clear old partial bytes before publishing new validators. If
                # interrupted between these operations, a zero-byte partial is
                # harmless; old bytes with new validators would not be safe.
                if not offset:
                    with part.open("wb"):
                        pass
                # Save validators before body writes so interrupted reads can be
                # resumed on the next invocation. Never append after a 200.
                _write_json(state_path, state)
                received = 0
                progress_at = time.monotonic()
                with part.open("ab" if offset else "wb") as output:
                    chunk = prefix
                    while chunk:
                        size_after = offset + received + len(chunk)
                        if max_bytes is not None and size_after > max_bytes:
                            raise DownloadError("Download exceeded the configured byte limit.")
                        if expected_size is not None and size_after > expected_size:
                            raise DownloadError("Download exceeded the expected publisher size.")
                        if received % (64 * CHUNK_SIZE) == 0:
                            _check_space(destination.parent, len(chunk), DownloadError)
                        output.write(chunk)
                        received += len(chunk)
                        if time.monotonic() - progress_at >= 5:
                            completed_mib = (offset + received) / CHUNK_SIZE
                            size_hint = f" / {target_total / CHUNK_SIZE:,.1f} MiB" if target_total is not None else " MiB"
                            print(f"Downloading {destination.name}: {completed_mib:,.1f}{size_hint}", file=sys.stderr, flush=True)
                            progress_at = time.monotonic()
                        chunk = response.read(CHUNK_SIZE)
                    output.flush()
                    os.fsync(output.fileno())
                if content_length is not None and received != content_length:
                    raise _RetryableDownload("Connection ended before the declared response length; the partial is preserved.")
                if total is not None and offset + received != total:
                    raise _RetryableDownload("Only part of the server object was received; the partial is preserved.")
                details = _hashes(part)
                if expected_size is not None and details["bytes"] < expected_size:
                    raise _RetryableDownload("Download is shorter than expected; the partial is preserved.")
                if not _digest_matches(details, expected_size, expected_md5, expected_sha256):
                    raise DownloadError("Publisher checksum or expected size does not match; the partial is preserved and not promoted to a completed file.")
                _validate_download_shape(part, destination)
                receipt = {"version": 1, "source_url": _url_display(url), "source_identity": identity,
                           "resolved_url": _url_display(response.geturl()), "retrieved_at": _utc_now(),
                           "etag": etag, "last_modified": modified, "content_type": content_type,
                           "publisher_size": expected_size, "publisher_md5": expected_md5,
                           "publisher_sha256": expected_sha256, **details,
                           "destination": str(destination)}
                os.replace(part, destination)
                _write_json(receipt_path, receipt)
                state_path.unlink(missing_ok=True)
                return {**receipt, "status": "downloaded"}
        except _RestartDownload as exc:
            restarts += 1
            if restarts > 2:
                raise DownloadError("Server object kept changing; retry later.") from exc
            part.unlink(missing_ok=True)
            state_path.unlink(missing_ok=True)
            state = {"version": 1, "source_url": _url_display(url), "source_identity": identity}
            continue
        except HTTPError as exc:
            if exc.code == 416 and offset:
                # A previous process may have finished the body before its
                # receipt write. Restart cleanly rather than assume completeness.
                part.unlink(missing_ok=True)
                state_path.unlink(missing_ok=True)
                state = {"version": 1, "source_url": _url_display(url), "source_identity": identity}
                last_error = DownloadError("Server rejected the stored range; restarting from the beginning.")
            elif exc.code in _TRANSIENT_STATUSES:
                last_error = DownloadError(f"Temporary HTTP {exc.code} from {p.hostname}.")
                retry_after = exc.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(int(retry_after), 20)
            else:
                raise DownloadError(f"HTTP {exc.code} from {p.hostname}. The publisher or network policy may restrict access; use the publisher's documented access route.") from None
        except (URLError, TimeoutError, ConnectionError, http.client.HTTPException, _RetryableDownload) as exc:
            # Network exception strings can contain URLs or credentials. Keep
            # user-facing diagnostics bounded and free of those raw messages.
            last_error = DownloadError(f"Transfer interrupted at {p.hostname} ({type(exc).__name__}); the partial is preserved.")
        failures += 1
        if failures <= retries:
            time.sleep(delay)
    raise DownloadError(f"Download did not complete after {retries + 1} attempt(s). {last_error}") from None


def _safe_member(name: str) -> str:
    """Normalize archive paths while rejecting POSIX and Windows escapes."""
    normalized = name.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if (not normalized or normalized.startswith("/") or "\x00" in normalized
            or any(p in ("..", "") or ":" in p for p in parts)):
        raise ExtractionError(f"Unsafe archive member path: {name!r}")
    if any(any(ord(character) < 32 or character in '<>"|?*' for character in p) for p in parts):
        raise ExtractionError(f"Non-portable Windows archive member path: {name!r}")
    if any(p.rstrip(". ") != p for p in parts):
        raise ExtractionError(f"Ambiguous Windows archive member path: {name!r}")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if any(p.split(".")[0].upper() in reserved for p in parts):
        raise ExtractionError(f"Reserved Windows archive member path: {name!r}")
    result = "/".join(p for p in parts if p != ".")
    if not result or result.split("/")[0].casefold() == _EXTRACTION_RECEIPT.casefold():
        raise ExtractionError(f"Reserved or empty archive member path: {name!r}")
    return result


def _verify_extraction(target: Path, receipt: dict, archive_sha256: str) -> bool:
    if receipt.get("archive_sha256") != archive_sha256 or not isinstance(receipt.get("files"), list):
        return False
    expected_paths = set()
    for entry in receipt["files"]:
        if not isinstance(entry, dict):
            return False
        try:
            name = _safe_member(entry["path"])
            path = target.joinpath(*PurePosixPath(name).parts)
            if any(parent.is_symlink() for parent in path.parents if parent != target and target in parent.parents):
                return False
            if path.is_symlink() or not path.is_file():
                return False
            details = _hashes(path)
            if details["bytes"] != entry["bytes"] or details["sha256"] != entry["sha256"]:
                return False
            expected_paths.add(name)
        except (OSError, KeyError, TypeError, ExtractionError):
            return False
    actual_paths = set()
    for current, directories, filenames in os.walk(target, followlinks=False):
        for name in directories:
            if Path(current, name).is_symlink():
                return False
        for name in filenames:
            path = Path(current, name)
            relative = path.relative_to(target).as_posix()
            if path.is_symlink():
                return False
            if relative != _EXTRACTION_RECEIPT:
                actual_paths.add(relative)
    return actual_paths == expected_paths


def extract_archive(archive: Path, target: Path, *, max_bytes: int = 100 * 1024**3,
                    force: bool = False) -> dict:
    """Safely extract a ZIP/TAR into a new directory and preserve the archive.

    Paths, links, devices, duplicate/case-colliding paths and declared expansion
    size are checked before extraction. Data writes are streaming and bounded by
    ``max_bytes``. An existing target is reused only after content verification.
    ``force`` replaces a conflicting target after successful extraction, retaining
    the former target as a sibling backup directory.
    """
    archive = Path(archive).expanduser().absolute()
    target = Path(target).expanduser().absolute()
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if archive.is_symlink() or not archive.is_file():
        raise ExtractionError(f"Archive must be a regular file: {archive}")
    if archive == target or target in archive.parents:
        raise ExtractionError("The extraction target cannot contain the source archive; choose a separate output directory.")
    if target.is_symlink() or target.exists() and not target.is_dir():
        raise ExtractionError(f"Extraction target is not a regular directory: {target}")
    archive_details = _hashes(archive)
    if target.exists():
        receipt_path = target / _EXTRACTION_RECEIPT
        if receipt_path.is_symlink():
            raise ExtractionError("Extraction receipt cannot be a symbolic link.")
        old = _read_json(receipt_path)
        if old and _verify_extraction(target, old, archive_details["sha256"]):
            if old.get("bytes", 0) > max_bytes:
                raise ExtractionError("Existing extraction exceeds the configured byte limit.")
            return {**old, "status": "existing", "target": str(target)}
        if not force:
            raise ExtractionError(f"Existing extraction directory has no matching verified receipt: {target}. Use force to preserve it as a backup and replace it.")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=target.name + ".extracting-", dir=target.parent))
    try:
        is_zip = zipfile.is_zipfile(archive)
        try:
            container = zipfile.ZipFile(archive) if is_zip else tarfile.open(archive, "r:*")
        except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
            raise ExtractionError("File is not a readable ZIP or TAR archive.") from exc
        with container:
            members = container.infolist() if is_zip else container.getmembers()
            planned = []
            known: dict[str, bool] = {}
            total = 0
            for member in members:
                raw_name = member.filename if is_zip else member.name
                # Common TAR tools emit a harmless root directory named '.'.
                is_root = raw_name.replace("\\", "/").rstrip("/") == "."
                if is_root and (member.is_dir() if is_zip else member.isdir()):
                    continue
                name = _safe_member(raw_name)
                if is_zip:
                    mode = member.external_attr >> 16
                    file_type = stat.S_IFMT(mode)
                    directory = member.is_dir()
                    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise ExtractionError(f"ZIP links or special files are not supported: {name}")
                    if file_type == stat.S_IFDIR and not directory:
                        raise ExtractionError(f"Ambiguous ZIP directory entry: {name}")
                    if member.flag_bits & 1:
                        raise ExtractionError(f"Encrypted ZIP entries are not supported: {name}")
                    size = member.file_size
                else:
                    directory = member.isdir()
                    if not (directory or member.isfile()):
                        raise ExtractionError(f"TAR links or special files are not supported: {name}")
                    size = member.size
                folded = name.casefold()
                if folded in known:
                    raise ExtractionError(f"Duplicate or case-colliding archive path: {name}")
                known[folded] = directory
                if size < 0:
                    raise ExtractionError("Archive contains a negative file size.")
                total += 0 if directory else size
                if total > max_bytes:
                    raise ExtractionError(f"Archive would expand beyond the configured limit of {max_bytes:,} bytes.")
                planned.append((member, name, directory, size))
            for _, name, _, _ in planned:
                parts = name.casefold().split("/")
                for index in range(1, len(parts)):
                    if known.get("/".join(parts[:index])) is False:
                        raise ExtractionError(f"Archive uses a file as a directory: {name}")
            _check_space(target.parent, total, ExtractionError)
            written = 0
            files = []
            for member, name, directory, size in planned:
                output_path = temporary.joinpath(*PurePosixPath(name).parts)
                if directory:
                    output_path.mkdir(parents=True, exist_ok=True)
                    continue
                output_path.parent.mkdir(parents=True, exist_ok=True)
                sha = hashlib.sha256()
                item_bytes = 0
                reader = container.open(member) if is_zip else container.extractfile(member)
                if reader is None:
                    raise ExtractionError(f"Cannot read archive member: {name}")
                with reader, output_path.open("xb") as output:
                    for chunk in iter(lambda: reader.read(CHUNK_SIZE), b""):
                        item_bytes += len(chunk)
                        written += len(chunk)
                        if item_bytes > size or written > max_bytes:
                            raise ExtractionError("Actual archive expansion exceeds declared size or configured limit.")
                        sha.update(chunk)
                        output.write(chunk)
                if item_bytes != size:
                    raise ExtractionError(f"Archive member size mismatch: {name}")
                files.append({"path": name, "bytes": item_bytes, "sha256": sha.hexdigest()})
        receipt = {"version": 1, "archive": str(archive), "archive_sha256": archive_details["sha256"],
                   "archive_bytes": archive_details["bytes"], "extracted_at": _utc_now(),
                   "target": str(target), "bytes": written, "file_count": len(files), "files": files}
        _write_json(temporary / _EXTRACTION_RECEIPT, receipt)
        backup = None
        if target.exists():
            backup = Path(tempfile.mkdtemp(prefix=target.name + ".backup-", dir=target.parent))
            backup.rmdir()
            os.replace(target, backup)
        try:
            os.replace(temporary, target)
        except BaseException:
            if backup and not target.exists():
                os.replace(backup, target)
            raise
        if backup:
            receipt["previous_target_backup"] = str(backup)
            _write_json(target / _EXTRACTION_RECEIPT, receipt)
        return {**receipt, "status": "extracted"}
    except (OSError, tarfile.TarError, zipfile.BadZipFile, RuntimeError) as exc:
        if isinstance(exc, ExtractionError):
            raise
        raise ExtractionError(f"Archive extraction failed ({type(exc).__name__}); the original archive and previous target are preserved.") from exc
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
