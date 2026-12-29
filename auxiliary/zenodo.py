"""Download records and files from Zenodo.

A shared, hardened downloader for the BrainLesion packages that fetch model
weights, atlases and other assets from `Zenodo <https://zenodo.org>`_.

Two entry points:

* :func:`fetch_record` keeps a local copy of the latest version of a Zenodo
  record, in ``{target_dir}/{folder_prefix}_v{version}``, and updates it when a
  new version is published.
* :func:`download_file` downloads a single file, optionally checking its MD5.

Both only issue GET requests and retry them on rate limiting (HTTP 429),
server errors (5xx), timeouts and dropped connections; interrupted downloads
resume where they stopped. A download only succeeds if its MD5 matches the
expected one. Downloads are staged in a temporary location, so a failed
download never leaves partial files behind or replaces a working local copy.

Every failure is raised as :class:`ZenodoException`. ``verbosity`` controls the
output of both functions:

* ``0``: warnings only (retries, falling back to a local copy)
* ``1`` (default): additionally a single progress line with speed and ETA. If
  stderr is not a terminal (e.g. a cluster log file), progress is logged every
  30 seconds instead.
* ``2``: additionally log every step and file

Only the Python standard library is used for networking.
"""

from __future__ import annotations

import contextlib
import email.utils
import hashlib
import http.client
import json
import os
import random
import re
import shutil
import ssl
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from collections import deque
from datetime import timezone
from email.message import Message
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Callable, Deque, Dict, Iterator, List, Optional
from typing import Tuple, Union
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from loguru import logger

__all__ = [
    "ZenodoException",
    "fetch_record",
    "download_file",
    "clear_cache",
]

ZENODO_API_URL = "https://zenodo.org/api/records"

# Timeout in seconds for connecting and for each read from the socket.
REQUEST_TIMEOUT = 60
CHUNK_SIZE = 128 * 1024

# Retry policy. Only GET requests are made, so every request is safe to retry.
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 6
BACKOFF_BASE = 2.0  # seconds
MAX_BACKOFF = 120.0  # seconds; also the longest wait a server may ask for
MAX_EXTRA_JITTER = 1.0  # seconds, added on top of a server-requested wait
CHECKSUM_RETRIES = 2  # full re-downloads after a checksum mismatch

# When a local copy exists, give up on checking for and downloading a newer
# version quickly, instead of blocking e.g. offline users.
UPDATE_TIMEOUT = 15
UPDATE_CHECK_RETRIES = 1
UPDATE_DOWNLOAD_RETRIES = 3
UPDATE_MAX_WAIT = 10.0

# Written into every completely downloaded record folder. Distinguishes it from
# unrelated folders and from ones that older downloaders left incomplete. Contains
# the folder prefix, because the folder name can be ambiguous: "model_v2_v1.0.0"
# also starts with "model_v".
MARKER_NAME = ".zenodo-complete"

PROGRESS_INTERVAL = 0.1  # seconds between updates of the progress line
PROGRESS_LOG_INTERVAL = 30.0  # seconds between progress logs without a terminal

_RATE_LIMIT_HEADERS = (
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
)

# Network errors: URLError, timeouts, resets and SSL errors are all OSErrors.
_NETWORK_ERRORS = (OSError, http.client.HTTPException)

# What zipfile raises for corrupt, encrypted or unsupported archives.
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError)

PathLike = Union[str, Path]


class ZenodoException(Exception):
    """Raised when a Zenodo record or file cannot be fetched."""


@contextlib.contextmanager
def _file_errors(action: str) -> Iterator[None]:
    """Turn OS errors (disk full, no permission, ...) into ZenodoExceptions."""
    try:
        yield
    except OSError as e:
        raise ZenodoException(f"Could not {action}: {e}") from e


# --------------------------------------------------------------------------
# Progress output
# --------------------------------------------------------------------------


def _format_size(size: float) -> str:
    return f"{size / 1e9:.2f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"


def _format_time(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def _is_interactive() -> bool:
    """Whether stderr can redraw a line: a terminal or a Jupyter notebook."""
    try:
        return sys.stderr.isatty() or "ipykernel" in sys.modules
    except (AttributeError, ValueError):  # stderr is None or closed
        return False


class _Progress:
    """Progress of one download (possibly many files) on a single line."""

    def __init__(self, label: str, verbosity: int, total: Optional[int] = None):
        self.label = label
        self.verbosity = verbosity
        self.total = total
        self.done = 0
        self._live = verbosity >= 1 and _is_interactive()
        self._received = 0  # unlike ``done``, never decreases
        self._start = self._last_output = time.monotonic()
        self._samples: Deque[Tuple[float, int]] = deque([(self._start, 0)])
        self._width = 0  # length of the line currently shown

    def __enter__(self) -> "_Progress":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.clear()

    def info(self, message: str) -> None:
        if self.verbosity >= 2:
            self.clear()
            logger.info(message)

    def warning(self, message: str) -> None:
        self.clear()
        logger.warning(message)

    def advance(self, size: int) -> None:
        self.done += size
        self._received += size
        now = time.monotonic()
        interval = PROGRESS_INTERVAL if self._live else PROGRESS_LOG_INTERVAL
        if self.verbosity < 1 or now - self._last_output < interval:
            return
        self._last_output = now
        # Speed over the last ~10 seconds (or the last interval, if longer).
        self._samples.append((now, self._received))
        while len(self._samples) > 2 and now - self._samples[1][0] > 10:
            self._samples.popleft()
        if self._live:
            self._draw(self._line())
        else:
            logger.info(self._line(bar=False))

    def rewind(self, size: int) -> None:
        """Discount ``size`` bytes that have to be downloaded again."""
        self.done -= size

    def status(self, message: str) -> None:
        """Show what is happening after or between downloads."""
        if self._live:
            self._draw(f"{self.label}: {message}")

    def finish(self) -> None:
        """Report success. Only call this once everything is verified."""
        if self.verbosity < 1:
            return
        elapsed = _format_time(time.monotonic() - self._start)
        message = (
            f"{self.label}: {_format_size(self.done)} downloaded in {elapsed}, "
            "checksum OK"
        )
        if self._live:
            self._draw(message)
            self._write("\n")
            self._width = 0
        else:
            logger.info(message)

    def clear(self) -> None:
        if self._width:
            self._write("\r" + " " * self._width + "\r")
            self._width = 0

    def _line(self, bar: bool = True) -> str:
        (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
        speed = (b1 - b0) / (t1 - t0) if t1 > t0 else 0.0
        if not self.total:
            return f"{self.label}: {_format_size(self.done)}, {speed / 1e6:.1f} MB/s"
        fraction = min(self.done / self.total, 1.0)
        filled = int(20 * fraction)
        eta = _format_time(max(self.total - self.done, 0) / speed) if speed else "?"
        return (
            f"{self.label}: {fraction:4.0%} "
            + (f"[{'#' * filled}{'-' * (20 - filled)}] " if bar else "")
            + f"{_format_size(self.done)} / {_format_size(self.total)}, "
            f"{speed / 1e6:.1f} MB/s, ETA {eta}"
        )

    def _draw(self, line: str) -> None:
        line = line[: max(shutil.get_terminal_size().columns - 1, 20)]
        self._write("\r" + line.ljust(self._width))
        self._width = len(line)

    @staticmethod
    def _write(text: str) -> None:
        # Failing to show progress must never fail the download.
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(text)
            sys.stderr.flush()


# --------------------------------------------------------------------------
# Retry handling
# --------------------------------------------------------------------------


def _parse_retry_after(
    value: Optional[str], now: Optional[float] = None
) -> Optional[float]:
    """Parse a ``Retry-After`` header: delta-seconds or an HTTP-date.

    Returns the number of seconds to wait, or ``None`` if the header is
    missing or malformed.
    """
    if value is None:
        return None
    value = value.strip()
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = time.time() if now is None else now
    return max(when.timestamp() - now, 0.0)


def _parse_rate_limit_reset(
    value: Optional[str], now: Optional[float] = None
) -> Optional[float]:
    """Parse ``X-RateLimit-Reset`` (a Unix timestamp) into seconds to wait."""
    if value is None:
        return None
    try:
        reset = float(value.strip())
    except ValueError:
        return None
    now = time.time() if now is None else now
    return max(reset - now, 0.0)


def _retry_delay(
    attempt: int, headers: Optional[Message], max_wait: float = MAX_BACKOFF
) -> float:
    """How long to wait before retry number ``attempt + 1``.

    Prefers what the server asks for (``Retry-After``, then
    ``X-RateLimit-Reset``) plus a little jitter, unless requests remain in the
    current rate limit window; otherwise exponential backoff with full jitter,
    so concurrent clients do not retry in lockstep.

    Raises:
        ZenodoException: If the server asks to wait longer than ``max_wait``.
    """
    requested = None
    # Zenodo sends these headers with every response, so they only ask for a wait
    # if no requests remain (or the server does not say).
    if headers is not None and (
        (headers.get("X-RateLimit-Remaining") or "0").strip() == "0"
    ):
        requested = _parse_retry_after(headers.get("Retry-After"))
        if requested is None:
            requested = _parse_rate_limit_reset(headers.get("X-RateLimit-Reset"))

    if requested is not None:
        if requested > max_wait:
            raise ZenodoException(
                f"Zenodo asked to wait {requested:.0f}s before retrying, longer than "
                f"the maximum of {max_wait:.0f}s. Please try again later."
            )
        return requested + random.uniform(0, MAX_EXTRA_JITTER)

    return random.uniform(0, min(max_wait, BACKOFF_BASE * 2**attempt))


def _rate_limit_info(headers: Optional[Message]) -> str:
    if headers is None:
        return ""
    values = [
        f"{h.lower()}={headers.get(h)}" for h in _RATE_LIMIT_HEADERS if headers.get(h)
    ]
    return f" [{', '.join(values)}]" if values else ""


def _http_error_details(error: HTTPError) -> str:
    """Zenodo explains errors in the response body; include it in messages."""
    try:
        body = error.read(2000).decode("utf-8", errors="replace").strip()
    except Exception:  # pragma: no cover - best effort only
        body = ""
    return f": {body}" if body else ""


def _is_permanent(error: BaseException) -> bool:
    """Whether retrying a network error is pointless."""
    reason = getattr(error, "reason", error)  # URLError wraps the actual error
    return isinstance(reason, (ssl.SSLCertVerificationError, http.client.InvalidURL))


def _with_retry(
    action: Callable[[], Any],
    what: str,
    progress: _Progress,
    retries: int = MAX_RETRIES,
    max_wait: float = MAX_BACKOFF,
    position: Callable[[], int] = lambda: 0,
) -> Any:
    """Run ``action()`` (which performs one GET), retrying transient failures.

    Args:
        action: Performs the request.
        what: Describes the request for messages.
        progress: Where to report retries.
        retries: How many times to retry in a row.
        max_wait: The longest time to wait before a retry.
        position: How far a resumable download got. Retries are counted anew
            whenever it advanced, so that large downloads survive many
            interruptions.

    Raises:
        ZenodoException: If the request failed for good.
    """
    attempt = 0
    furthest = 0
    while True:
        try:
            return action()
        except HTTPError as e:
            reason, headers, error = f"HTTP {e.code}", e.headers, e
            final = e.code not in RETRY_STATUS_CODES
        except _NETWORK_ERRORS as e:
            reason, headers, error = str(e) or repr(e), None, e
            final = _is_permanent(e)

        if position() >= furthest + 1024 * 1024:
            furthest = position()
            attempt = 0
        if final or attempt >= retries:
            details = _http_error_details(error) if isinstance(error, HTTPError) else ""
            raise ZenodoException(
                f"Failed to get {what} from Zenodo ({reason}){details}"
            ) from error

        delay = _retry_delay(attempt, headers, max_wait)
        attempt += 1
        progress.warning(
            f"Zenodo request for {what} failed ({reason}){_rate_limit_info(headers)}; "
            f"retrying in {delay:.1f}s ({attempt}/{retries})"
        )
        time.sleep(delay)


def _open(url: str, timeout: float = REQUEST_TIMEOUT, offset: int = 0) -> Any:
    headers = {"Accept": "application/json, */*"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    # Percent-encode characters such as spaces, but keep existing escapes.
    url = quote(url, safe="%/:=&?~#+!$,;'@()*[]")
    return urlopen(Request(url, headers=headers), timeout=timeout)


# --------------------------------------------------------------------------
# Single files
# --------------------------------------------------------------------------


def _parse_md5(value: Any) -> Optional[str]:
    """Return the hex digest from ``"md5:<hex>"`` or ``"<hex>"``, else None."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(?:md5:)?([0-9a-f]{32})", value.strip().lower())
    return match.group(1) if match else None


class _Transfer:
    """Downloads ``url`` into the open ``file``, resuming between attempts."""

    def __init__(
        self,
        url: str,
        file: BinaryIO,
        md5: Optional[str],
        what: str,
        progress: _Progress,
        timeout: float = REQUEST_TIMEOUT,
    ):
        self.url = url
        self.file = file
        self.expected = md5
        self.server_md5: Optional[str] = None  # what Zenodo says it is sending
        self.what = what
        self.progress = progress
        self.timeout = timeout
        self.received = 0
        self.md5 = hashlib.md5()

    def restart(self) -> None:
        self.progress.rewind(self.received)
        self.received = 0
        self.md5 = hashlib.md5()
        with _file_errors(f"write {self.what}"):
            self.file.seek(0)
            self.file.truncate()

    def attempt(self) -> None:
        try:
            response = _open(self.url, timeout=self.timeout, offset=self.received)
        except HTTPError as e:
            if e.code == 416 and self.received:  # cannot resume from here
                self.restart()
                raise ConnectionError("download could not be resumed") from e
            raise
        with response:
            content_range = response.headers.get("Content-Range") or ""
            if self.received and not (
                response.status == 206
                and content_range.startswith(f"bytes {self.received}-")
            ):
                self.restart()  # the server sends the whole file again

            self.server_md5 = (
                _parse_md5(response.headers.get("OC-Checksum")) or self.server_md5
            )
            self.expected = self.expected or self.server_md5
            if self.expected is None:
                raise ZenodoException(
                    f"Cannot verify {self.what}: no MD5 checksum was given and the "
                    "server does not provide one"
                )

            total = None
            length = response.headers.get("Content-Length") or ""
            if length.isdigit():
                total = self.received + int(length)
                if self.progress.total is None:
                    self.progress.total = total

            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                with _file_errors(f"write {self.what}"):
                    self.file.write(chunk)
                self.md5.update(chunk)
                self.received += len(chunk)
                self.progress.advance(len(chunk))

        # http.client does not report a connection closed early.
        if total is not None and self.received != total:
            raise ConnectionError(
                f"connection closed after {self.received} of {total} bytes"
            )


def _download_verified(
    url: str,
    destination: Path,
    md5: Optional[str],
    what: str,
    progress: _Progress,
    is_update: bool = False,
) -> None:
    """Download ``url`` to ``destination``; return only if its MD5 is correct.

    With ``is_update``, give up quickly because there is a local copy.
    """
    attempt = 0
    while True:
        with _file_errors(f"write {what}"), open(destination, "wb") as f:
            timeout = UPDATE_TIMEOUT if is_update else REQUEST_TIMEOUT
            transfer = _Transfer(url, f, md5, what, progress, timeout)
            _with_retry(
                transfer.attempt,
                what,
                progress,
                retries=UPDATE_DOWNLOAD_RETRIES if is_update else MAX_RETRIES,
                max_wait=UPDATE_MAX_WAIT if is_update else MAX_BACKOFF,
                position=lambda: transfer.received,
            )
        digest = transfer.md5.hexdigest()
        if digest == transfer.expected:
            progress.info(f"Downloaded {what} (md5 {digest} verified)")
            return

        progress.rewind(transfer.received)
        mismatch = (
            f"Checksum mismatch for {what}: expected md5 {transfer.expected}, "
            f"got {digest}"
        )
        # If this is exactly what Zenodo meant to send, trying again is futile.
        if digest == transfer.server_md5 or attempt >= CHECKSUM_RETRIES:
            raise ZenodoException(mismatch)
        attempt += 1
        progress.warning(
            f"{mismatch}; downloading it again ({attempt}/{CHECKSUM_RETRIES})"
        )


def _make_readable(path: Path, mode: int) -> None:
    """Undo the private permissions of tempfile, if the file system allows."""
    with contextlib.suppress(OSError):
        path.chmod(mode)


def download_file(
    url: str,
    destination: PathLike,
    md5: Optional[str] = None,
    verbosity: int = 1,
) -> Path:
    """Download a single file and verify its MD5.

    The file is written to a temporary file next to ``destination``, verified
    and only then moved into place. An existing ``destination`` is replaced
    only after a successful download.

    Args:
        url: The URL to download, e.g. a Zenodo files API URL
            (``https://zenodo.org/api/records/<id>/files/<name>/content``).
        destination: Where to store the file.
        md5: Expected MD5 hex digest. Defaults to the checksum Zenodo sends
            along with the file.
        verbosity: 0 for warnings only, 1 for a progress line, 2 to log details.

    Returns:
        Path: The absolute path of ``destination``.

    Raises:
        ZenodoException: If the download fails after all retries, the file
            cannot be written, the checksum does not match or there is no
            checksum to verify the file with.
        ValueError: If ``md5`` is not a valid MD5 hex digest.
    """
    if md5 is not None and _parse_md5(md5) is None:
        raise ValueError(f"Not an MD5 hex digest: {md5!r}")
    destination = Path(destination).absolute()

    with _file_errors(f"save {destination}"), _Progress(
        destination.name, verbosity
    ) as progress:
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=destination.parent, prefix=f".{destination.name}.tmp."
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            progress.info(f"Downloading {url} ...")
            _download_verified(
                url, tmp_path, _parse_md5(md5), f"'{destination.name}'", progress
            )
            _make_readable(tmp_path, 0o644)
            tmp_path.replace(destination)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        progress.finish()
    return destination


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------

# Process-level cache: (record_id, absolute target_dir, folder_prefix) -> folder
_cache: Dict[Tuple[str, Path, str], Path] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    """Forget which records were already fetched in this process."""
    with _cache_lock:
        _cache.clear()


def fetch_record(
    record_id: str,
    target_dir: PathLike,
    folder_prefix: Optional[str] = None,
    label: str = "Zenodo record",
    extract_archives: bool = True,
    verbosity: int = 1,
) -> Path:
    """Make sure the latest version of a Zenodo record is available locally.

    The record's files are stored in ``{target_dir}/{folder_prefix}_v{version}``.
    If that folder already exists for the latest version on Zenodo, nothing is
    downloaded. If a newer version is published, it is downloaded and the old
    folder is removed afterwards. If that fails for any reason (offline, HTTP
    error, checksum mismatch, disk full, ...), the latest local version is used
    (with a warning).

    Only folders this function completed, or whose name ends in a plain version
    number such as ``_v1.0.0`` (created by older downloaders), count as local
    versions. A folder of an older downloader that is visibly incomplete is
    downloaded again.

    Records without a version are stored under the ID of their latest version.

    Results are cached for the lifetime of the process, so calling this once
    per subject in a loop only contacts Zenodo once.

    Args:
        record_id: The Zenodo record ID. Use the ID that represents all
            versions ("Cite all versions" on Zenodo) to receive updates; the ID
            of a specific version always refers to that version.
        target_dir: The folder that holds the versioned record folders.
        folder_prefix: Name prefix of the versioned folders. Defaults to
            ``record_id``. Set it to keep using folders created by older
            downloaders (e.g. ``"weights"`` for ``weights_v1.0.0``). Records
            sharing a ``target_dir`` need different prefixes.
        label: A human-readable name for log and error messages.
        extract_archives: Whether to extract ``.zip`` files (including zips
            nested in them) after downloading, deleting the archives. Nested
            zips are extracted into the folder that contains them. This only
            applies when a version is downloaded, not to one that is already
            present; to have a record in both forms, use two different
            ``folder_prefix`` values.
        verbosity: 0 for warnings only, 1 for a progress line, 2 to log details.

    Returns:
        Path: The absolute path of the folder containing the record's files.

    Raises:
        ZenodoException: If the record is not available locally and cannot
            be downloaded.
    """
    # Absolute, so that results stay valid if the working directory changes. The
    # prefix may contain folders ("models/weights"), which belong to target_dir.
    base = Path(target_dir, folder_prefix or str(record_id)).absolute()
    target_dir, folder_prefix = base.parent, base.name
    key = (str(record_id), target_dir, folder_prefix)

    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None and _is_populated(cached):
        return cached

    with _Progress(label, verbosity) as progress:
        result = _fetch_record_uncached(
            str(record_id), target_dir, folder_prefix, extract_archives, progress
        )
    with _cache_lock:
        _cache[key] = result
    return result


def _fetch_record_uncached(
    record_id: str,
    target_dir: Path,
    folder_prefix: str,
    extract_archives: bool,
    progress: _Progress,
) -> Path:
    label = progress.label
    with _file_errors(f"read {target_dir}"):
        local = _latest_local_folder(target_dir, folder_prefix)

    try:
        version, files = _get_record(record_id, progress, is_update=local is not None)
        # The version is remote input: keep it from adding path components.
        version = re.sub(r"[^\w.+-]", "_", version)
        folder = target_dir / f"{folder_prefix}_v{version}"
        with _file_errors(f"read {folder}"):
            present = _is_populated(folder)
            complete = present and (
                _has_marker(folder) or _looks_complete(folder, files, extract_archives)
            )
        if complete:
            progress.info(f"Latest {label} ({version}) already present: {folder}")
            return folder

        if present:
            progress.warning(f"{folder} is incomplete; downloading {label} again")
            if local == folder:
                with _file_errors(f"read {target_dir}"):
                    local = _latest_local_folder(
                        target_dir, folder_prefix, exclude=folder
                    )
        elif local is None:
            progress.info(f"{label} not found locally. Downloading version {version}")
        else:
            progress.info(f"New version of {label} ({version}). Replacing {local.name}")
        with _file_errors(f"store {label} in {target_dir}"):
            _download_record(
                files,
                folder,
                folder_prefix,
                extract_archives,
                progress,
                is_update=local is not None,
            )
    except ZenodoException as e:
        with _file_errors(f"read {target_dir}"):
            if local is None or not _is_populated(local):
                # Another process may have downloaded or updated the record.
                local = _latest_local_folder(target_dir, folder_prefix)
                if local is not None and not _has_marker(local):
                    local = None
        if local is None:
            raise ZenodoException(
                f"No complete local copy of {label} found, and it could not be "
                f"downloaded: {e}"
            ) from e
        progress.warning(f"{e}. Using the local copy of {label}: {local}")
        return local

    if local is not None:
        shutil.rmtree(local, ignore_errors=True)
        if local.exists():
            progress.warning(f"Could not completely delete the old version {local}")
    return folder


def _get_record(
    record_id: str, progress: _Progress, is_update: bool = False
) -> Tuple[str, List[Dict[str, Any]]]:
    """Return ``(version, files)`` for the latest version of the record.

    With ``is_update``, give up quickly because there is a local copy.
    """
    url = f"{ZENODO_API_URL}/{record_id}"
    timeout = UPDATE_TIMEOUT if is_update else REQUEST_TIMEOUT

    def get() -> bytes:
        with _open(url, timeout=timeout) as response:
            return response.read()

    body = _with_retry(
        get,
        f"record {record_id}",
        progress,
        retries=UPDATE_CHECK_RETRIES if is_update else MAX_RETRIES,
        max_wait=UPDATE_MAX_WAIT if is_update else MAX_BACKOFF,
    )
    try:
        data = json.loads(body)
        version = data["metadata"].get("version") or data["id"]
        return str(version), _parse_files(data)
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise ZenodoException(
            f"Unexpected Zenodo response for record {record_id}: {e!r}"
        ) from e


def _parse_files(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Normalise the file list to ``{"key", "url", "md5", "size"}`` dicts."""
    files = []
    for entry in data.get("files") or []:
        key = entry["key"]
        url = entry["links"]["self"]
        if not isinstance(key, str) or not isinstance(url, str):
            raise ValueError(f"invalid file entry: {entry!r}")
        md5 = _parse_md5(entry.get("checksum"))
        if md5 is None:
            raise ValueError(f"no MD5 checksum to verify file {key!r} with")
        size = entry.get("size")
        files.append(
            {
                "key": key,
                "url": url,
                "md5": md5,
                "size": size if isinstance(size, int) else None,
            }
        )
    if not files:
        raise ValueError("record has no downloadable files")
    return files


def _download_record(
    files: List[Dict[str, Any]],
    folder: Path,
    folder_prefix: str,
    extract_archives: bool,
    progress: _Progress,
    is_update: bool = False,
) -> None:
    """Download all files into ``folder``, staged in a temporary folder.

    An existing ``folder`` without a marker is replaced.
    """
    folder.parent.mkdir(parents=True, exist_ok=True)
    if all(file["size"] is not None for file in files):
        progress.total = sum(file["size"] for file in files)
        free = shutil.disk_usage(folder.parent).free
        if free < progress.total:
            raise ZenodoException(
                f"Not enough disk space in {folder.parent}: "
                f"{_format_size(progress.total)} needed, {_format_size(free)} free"
            )

    # Archives last, so that extracting them can detect all name clashes.
    files = sorted(files, key=lambda file: _is_zip(file["key"]))
    staging = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f".{folder.name}.tmp."))
    try:
        for file in files:
            destination = _safe_join(staging, file["key"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            what = f"'{file['key']}'"
            if destination.exists():  # e.g. "A.txt" and "a.txt" on Windows or macOS
                raise ZenodoException(
                    f"{what} would overwrite another file of the record"
                )
            progress.info(f"Downloading {what} ...")
            _download_verified(
                file["url"], destination, file["md5"], what, progress, is_update
            )
            if extract_archives and _is_zip(file["key"]):
                progress.info(f"Extracting {what} ...")
                progress.status(f"extracting {what} ...")
                try:
                    _extract_zip(destination, destination.parent)
                except _ZIP_ERRORS as e:
                    raise ZenodoException(f"Could not extract {what}: {e}") from e

        (staging / MARKER_NAME).write_text(folder_prefix, encoding="utf-8")
        for path in (staging, *staging.rglob("*")):
            _make_readable(path, 0o755 if path.is_dir() else 0o644)
        _publish(staging, folder, progress)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    progress.finish()
    progress.info(f"Stored in {folder}")


def _publish(staging: Path, folder: Path, progress: _Progress) -> None:
    """Move ``staging`` to ``folder``, replacing it unless it has a marker."""
    replaced = None
    if folder.exists() and not _has_marker(folder):
        # Left behind by an older downloader. Restored if the move fails.
        replaced = staging.with_name(f"{staging.name}.old")
        folder.rename(replaced)
    try:
        staging.rename(folder)
    except OSError:
        if _has_marker(folder):
            progress.info(f"{folder} was created concurrently; using it")
        else:
            if replaced is not None:
                replaced.rename(folder)
            raise
    if replaced is not None:
        shutil.rmtree(replaced, ignore_errors=True)


def _is_zip(name: str) -> bool:
    return name.lower().endswith(".zip")


def _safe_join(base: Path, name: str) -> Path:
    """Join ``name`` (from remote metadata) onto ``base``, refusing to escape it.

    Only looks at the name, without resolving symlinks: users may have replaced
    files of a local copy with links to a shared location.
    """
    path = Path(name)
    # The anchor is a leading slash or, on Windows, also a drive such as "C:".
    if path.anchor or ".." in path.parts or not path.parts:
        raise ZenodoException(f"Unsafe file name in Zenodo record: {name!r}")
    return base / path


def _extract_zip(zip_path: Path, folder: Path) -> None:
    """Extract ``zip_path`` into ``folder``, then nested zips next to themselves.

    Raises:
        ZenodoException: If a file would overwrite a different one.
    """
    # Move the archive aside, in case it contains a file with its own name.
    archive = zip_path.with_name(f".extracting.{zip_path.name}")
    zip_path.rename(archive)
    with zipfile.ZipFile(archive) as z:
        for member in z.infolist():
            if z.getinfo(member.filename) is not member:
                continue  # replaced by a later entry with the same name
            # Some Windows tools wrongly use backslashes, which other systems
            # would take for a part of the file name.
            member.filename = member.filename.replace("\\", "/")
            if not PurePosixPath(member.filename).parts:
                continue  # "./", the root folder of the archive
            path = _safe_join(folder, member.filename)
            if (
                not member.is_dir()
                and path.exists()
                and not _is_os_metadata(member.filename)
                and not _has_content(path, member)
            ):
                raise ZenodoException(
                    f"'{zip_path.name}' would overwrite another file of the record: "
                    f"{member.filename!r}"
                )
            # One by one, to also detect clashes within the archive, e.g. of
            # "A.txt" and "a.txt" on Windows or macOS.
            z.extract(member, folder)
    archive.unlink()
    for nested in sorted(
        p for p in folder.rglob("*") if _is_zip(p.name) and not p.name.startswith("._")
    ):
        if nested.is_file():
            _extract_zip(nested, nested.parent)


def _is_os_metadata(name: str) -> bool:
    """Files macOS adds to zips. They often clash, but nobody needs them."""
    path = PurePosixPath(name)  # zips use forward slashes on every system
    return path.parts[0] == "__MACOSX" or path.name == ".DS_Store"


def _has_content(path: Path, member: zipfile.ZipInfo) -> bool:
    """Whether the file ``path`` has the same content as a zip member."""
    if not path.is_file() or path.stat().st_size != member.file_size:
        return False
    crc = 0
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK_SIZE):
            crc = zlib.crc32(chunk, crc)
    return crc == member.CRC


def _version_key(version: str) -> Tuple[int, Tuple]:
    """Sort key for versions: numeric versions (``1.10.0``) by number. All
    others sort alphabetically and before (i.e. older than) any numeric one."""
    parts = version.lstrip("vV").split(".")
    try:
        return (1, tuple(int(p) for p in parts))
    except ValueError:
        return (0, (version,))


def _is_populated(folder: Path) -> bool:
    return folder.is_dir() and any(folder.iterdir())


def _has_marker(folder: Path) -> bool:
    return (folder / MARKER_NAME).is_file()


def _is_local_version(folder: Path, folder_prefix: str) -> bool:
    """Whether ``folder`` holds a version of the record with this prefix.

    Old versions get deleted, so this must not accept the folders of other
    records or unrelated ones such as ``weights_validation``: the marker has to
    name the prefix. Without a marker, a plain version number is required.
    """
    start = f"{folder_prefix}_v"
    if not folder.name.startswith(start) or not _is_populated(folder):
        return False
    if _has_marker(folder):
        marker = (folder / MARKER_NAME).read_text(encoding="utf-8", errors="replace")
        return marker == folder_prefix
    version = folder.name[len(start) :]
    return re.fullmatch(r"[vV]?\d+(\.\d+)*", version, re.ASCII) is not None


def _looks_complete(
    folder: Path, files: List[Dict[str, Any]], extract_archives: bool
) -> bool:
    """Whether a folder without a marker shows no sign of an aborted download.

    Older downloaders deleted a record's zips after extracting them, so one that
    is still there means that they were interrupted. Files missing from an
    extracted zip cannot be detected.
    """
    for file in files:
        path = _safe_join(folder, file["key"])
        if extract_archives and _is_zip(file["key"]):
            if path.is_file():
                return False
        elif not path.is_file() or file["size"] not in (None, path.stat().st_size):
            return False
    return True


def _latest_local_folder(
    target_dir: Path, folder_prefix: str, exclude: Optional[Path] = None
) -> Optional[Path]:
    """The local copy with the highest version, if any."""
    if not target_dir.is_dir():
        return None
    prefix = f"{folder_prefix}_v"
    candidates = [
        p
        for p in target_dir.iterdir()
        if p != exclude and _is_local_version(p, folder_prefix)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: _version_key(p.name[len(prefix) :]))
