import errno
import hashlib
import io
import json
import os
import socket
import ssl
import threading
import time
import zipfile
from email.message import Message
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from auxiliary import zenodo
from auxiliary.zenodo import ZenodoException, download_file, fetch_record

API = zenodo.ZENODO_API_URL


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    status = 200

    def __init__(self, data):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Length"] = str(len(data))
        self.headers["OC-Checksum"] = f"MD5:{md5(data)}"


class FakeZenodo:
    """Stands in for ``urlopen``: serves queued responses per URL.

    A response is bytes, a dict (served as JSON) or an exception to raise.
    The last response for a URL is repeated once the queue is exhausted.
    """

    def __init__(self):
        self.routes = {}
        self.calls = []

    def add(self, url, *responses):
        self.routes.setdefault(url, []).extend(responses)

    def __call__(self, request, timeout=None):
        url = request.full_url if isinstance(request, Request) else request
        self.calls.append(url)
        if url not in self.routes:
            raise http_error(url, 404, b'{"message": "not found"}')
        queue = self.routes[url]
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(response, BaseException):
            raise response
        if isinstance(response, dict):
            response = json.dumps(response).encode()
        return FakeResponse(response)

    def count(self, url):
        return self.calls.count(url)


def http_error(url, code, body=b"", headers=None):
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return HTTPError(url, code, "error", msg, io.BytesIO(body))


def md5(data):
    return hashlib.md5(data).hexdigest()


def file_url(record_id, key):
    return f"{API}/{record_id}/files/{key}/content"


def record(record_id, version, files):
    """A Zenodo record response for ``files`` ({key: bytes})."""
    entries = []
    for key, data in files.items():
        entries.append(
            {
                "key": key,
                "size": len(data),
                "checksum": f"md5:{md5(data)}",
                "links": {"self": file_url(record_id, key)},
            }
        )
    return {"metadata": {"version": version}, "files": entries, "links": {}}


def serve_record(fake, record_id, version, files):
    fake.add(f"{API}/{record_id}", record(record_id, version, files))
    for key, data in files.items():
        fake.add(file_url(record_id, key), data)


def zip_bytes(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buffer.getvalue()


def entries(folder):
    """Everything in ``folder``, except for the markers of complete records."""
    return sorted(
        p.relative_to(folder).as_posix()
        for p in folder.rglob("*")
        if p.name != zenodo.MARKER_NAME
    )


def make_folder(path, files, marker=False):
    path.mkdir()
    for name, data in files.items():
        (path / name).write_bytes(data)
    if marker:
        prefix = path.name.rpartition("_v")[0]
        (path / zenodo.MARKER_NAME).write_text(prefix, encoding="utf-8")
    return path


@pytest.fixture
def fake(monkeypatch):
    fake = FakeZenodo()
    monkeypatch.setattr(zenodo, "urlopen", fake)
    return fake


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(zenodo.time, "sleep", calls.append)
    return calls


@pytest.fixture(autouse=True)
def clean_cache():
    zenodo.clear_cache()
    yield
    zenodo.clear_cache()


# ---------------------------------------------------------------------------
# Retry-After / rate-limit parsing and backoff
# ---------------------------------------------------------------------------


def test_retry_after_seconds():
    assert zenodo._parse_retry_after("12") == 12.0
    assert zenodo._parse_retry_after(" 0 ") == 0.0


def test_retry_after_http_date():
    now = datetime(2026, 12, 17, 7, 9, 48, tzinfo=timezone.utc)
    header = format_datetime(now + timedelta(seconds=12), usegmt=True)
    assert zenodo._parse_retry_after(header, now=now.timestamp()) == pytest.approx(12)


def test_retry_after_in_the_past_is_zero():
    assert zenodo._parse_retry_after("Wed, 01 Jan 2020 00:00:00 GMT") == 0.0


@pytest.mark.parametrize("value", [None, "", "soon", "-"])
def test_retry_after_invalid(value):
    assert zenodo._parse_retry_after(value) is None


def test_rate_limit_reset():
    assert zenodo._parse_rate_limit_reset("1010", now=1000) == 10.0
    assert zenodo._parse_rate_limit_reset("900", now=1000) == 0.0
    assert zenodo._parse_rate_limit_reset("x") is None


def headers(**values):
    msg = Message()
    for k, v in values.items():
        msg[k.replace("_", "-")] = v
    return msg


def test_delay_prefers_retry_after(monkeypatch):
    monkeypatch.setattr(zenodo.random, "uniform", lambda a, b: b)
    delay = zenodo._retry_delay(0, headers(Retry_After="7", X_RateLimit_Reset="1"))
    assert delay == 7 + zenodo.MAX_EXTRA_JITTER


def test_delay_falls_back_to_rate_limit_reset(monkeypatch):
    monkeypatch.setattr(zenodo.random, "uniform", lambda a, b: 0)
    reset = str(time.time() + 30)
    assert zenodo._retry_delay(0, headers(X_RateLimit_Reset=reset)) == pytest.approx(
        30, abs=1
    )


@pytest.mark.parametrize("attempt", range(10))
def test_delay_full_jitter_bounds(monkeypatch, attempt):
    seen = []
    monkeypatch.setattr(zenodo.random, "uniform", lambda a, b: seen.append((a, b)) or b)
    delay = zenodo._retry_delay(attempt, None)
    upper = min(zenodo.MAX_BACKOFF, zenodo.BACKOFF_BASE * 2**attempt)
    assert seen == [(0, upper)]
    assert delay == upper


@pytest.mark.parametrize("name", ["Retry_After", "X_RateLimit_Reset"])
@pytest.mark.parametrize("remaining, waits", [("0", True), ("132", False)])
def test_delay_only_follows_exhausted_rate_limit(monkeypatch, name, remaining, waits):
    # Zenodo sends these headers with every response, not only with HTTP 429.
    monkeypatch.setattr(zenodo.random, "uniform", lambda a, b: 0)
    value = "60" if name == "Retry_After" else str(time.time() + 60)
    delay = zenodo._retry_delay(
        0, headers(**{name: value, "X_RateLimit_Remaining": remaining})
    )
    assert delay == pytest.approx(60 if waits else 0, abs=1)


def test_delay_refuses_waits_above_maximum():
    with pytest.raises(ZenodoException, match="wait"):
        zenodo._retry_delay(0, headers(Retry_After=str(zenodo.MAX_BACKOFF + 1)))


# ---------------------------------------------------------------------------
# download_file
# ---------------------------------------------------------------------------

URL = "https://zenodo.org/api/records/1/files/w.model/content"
DATA = b"model weights"


def test_download_file(fake, tmp_path):
    fake.add(URL, DATA)
    dest = download_file(URL, tmp_path / "sub" / "w.model", md5=md5(DATA))
    assert dest.read_bytes() == DATA
    assert entries(tmp_path) == ["sub", "sub/w.model"]
    assert dest.stat().st_mode & 0o777 == 0o644


def test_download_file_retries_429_with_retry_after(
    fake, sleeps, monkeypatch, tmp_path
):
    monkeypatch.setattr(zenodo.random, "uniform", lambda a, b: 0)
    fake.add(URL, http_error(URL, 429, headers={"Retry-After": "5"}), DATA)
    download_file(URL, tmp_path / "w.model", md5=md5(DATA))
    assert fake.count(URL) == 2
    assert sleeps == [5.0]


def test_download_file_logs_rate_limit_headers(fake, sleeps, tmp_path):
    messages = []
    handler = zenodo.logger.add(messages.append, level="WARNING")
    try:
        fake.add(
            URL,
            http_error(
                URL,
                429,
                headers={
                    "Retry-After": "1",
                    "X-RateLimit-Limit": "133",
                    "X-RateLimit-Remaining": "0",
                },
            ),
            DATA,
        )
        download_file(URL, tmp_path / "w.model")
    finally:
        zenodo.logger.remove(handler)
    assert "x-ratelimit-limit=133" in messages[0]
    assert "x-ratelimit-remaining=0" in messages[0]


@pytest.mark.parametrize(
    "error",
    [
        socket.timeout("timed out"),
        ConnectionResetError("reset"),
        URLError("unreachable"),
        http_error(URL, 503),
    ],
)
def test_download_file_retries_transient_errors(fake, sleeps, tmp_path, error):
    fake.add(URL, error, DATA)
    download_file(URL, tmp_path / "w.model")
    assert (tmp_path / "w.model").read_bytes() == DATA


def test_download_file_gives_up(fake, sleeps, tmp_path):
    fake.add(URL, http_error(URL, 429))
    with pytest.raises(ZenodoException, match="HTTP 429"):
        download_file(URL, tmp_path / "w.model")
    assert fake.count(URL) == zenodo.MAX_RETRIES + 1
    assert entries(tmp_path) == []


def test_download_file_no_retry_on_404_and_shows_body(fake, sleeps, tmp_path):
    fake.add(URL, http_error(URL, 404, b'{"message": "The file does not exist"}'))
    with pytest.raises(ZenodoException, match="The file does not exist"):
        download_file(URL, tmp_path / "w.model")
    assert fake.count(URL) == 1
    assert sleeps == []


def test_download_file_checksum_mismatch_keeps_existing(fake, tmp_path):
    (tmp_path / "w.model").write_bytes(b"old")
    fake.add(URL, b"corrupt")
    with pytest.raises(ZenodoException, match="Checksum mismatch"):
        download_file(URL, tmp_path / "w.model", md5=md5(DATA))
    assert entries(tmp_path) == ["w.model"]
    assert (tmp_path / "w.model").read_bytes() == b"old"


# ---------------------------------------------------------------------------
# fetch_record
# ---------------------------------------------------------------------------

RID = "123"


def test_fetch_record_downloads(fake, tmp_path):
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A", "b.txt": b"B"})
    folder = fetch_record(RID, tmp_path)
    assert folder == tmp_path / f"{RID}_v1.0.0"
    assert entries(folder) == ["a.txt", "b.txt"]
    assert entries(tmp_path) == [
        f"{RID}_v1.0.0",
        f"{RID}_v1.0.0/a.txt",
        f"{RID}_v1.0.0/b.txt",
    ]


def test_fetch_record_folder_permissions(fake, tmp_path):
    files = {"a.txt": b"A", "b.zip": zip_bytes({"sub/b.txt": b"B"})}
    serve_record(fake, RID, "1.0.0", files)
    umask = os.umask(0o077)
    try:
        folder = fetch_record(RID, tmp_path)
    finally:
        os.umask(umask)
    for path in [folder, folder / "sub"]:
        assert path.stat().st_mode & 0o777 == 0o755
    for path in [folder / "a.txt", folder / "sub/b.txt"]:
        assert path.stat().st_mode & 0o777 == 0o644


def test_nested_zips_are_extracted_next_to_themselves(fake, tmp_path):
    folds = {f"fold{i}/w.zip": zip_bytes({"model.pt": b"%d" % i}) for i in (0, 1)}
    serve_record(fake, RID, "1.0.0", {"bundle.zip": zip_bytes(folds)})
    folder = fetch_record(RID, tmp_path)
    assert (folder / "fold0/model.pt").read_bytes() == b"0"
    assert (folder / "fold1/model.pt").read_bytes() == b"1"


@pytest.mark.parametrize(
    "files",
    [
        {"a.zip": {"model.pt": b"0"}, "b.zip": {"model.pt": b"1"}},
        {"a.zip": {"model.pt": b"0"}, "model.pt": b"1"},  # in either order
        {"model.pt": b"1", "a.zip": {"model.pt": b"0"}},
        {"a.zip": {"x": b"file"}, "b.zip": {"x/model.pt": b"folder"}},
    ],
)
def test_clashing_files_are_refused(fake, tmp_path, files):
    files = {k: zip_bytes(v) if isinstance(v, dict) else v for k, v in files.items()}
    serve_record(fake, RID, "1.0.0", files)
    with pytest.raises(ZenodoException):
        fetch_record(RID, tmp_path)
    assert entries(tmp_path) == []


def test_harmless_clashes_are_accepted(fake, tmp_path):
    shared = {"LICENSE": b"L"}
    files = {
        "a.zip": zip_bytes({**shared, ".DS_Store": b"1", "__MACOSX/._x": b"1"}),
        "b.zip": zip_bytes({**shared, ".DS_Store": b"2", "__MACOSX/._x": b"2"}),
    }
    serve_record(fake, RID, "1.0.0", files)
    assert "LICENSE" in entries(fetch_record(RID, tmp_path))


def test_fetch_record_extracts_nested_zips(fake, tmp_path):
    inner = zip_bytes({"weights/model.pt": b"W"})
    outer = zip_bytes({"inner.zip": inner, "readme.txt": b"R"})
    serve_record(fake, RID, "1.0.0", {"bundle.zip": outer})
    folder = fetch_record(RID, tmp_path)
    assert entries(folder) == ["readme.txt", "weights", "weights/model.pt"]


def test_macos_metadata_of_nested_zips_is_not_extracted(fake, tmp_path):
    inner = zip_bytes({"model.pt": b"W"})
    outer = zip_bytes({"inner.zip": inner, "__MACOSX/._inner.zip": b"x"})
    serve_record(fake, RID, "1.0.0", {"w.zip": outer})
    folder = fetch_record(RID, tmp_path)
    assert (folder / "model.pt").read_bytes() == b"W"


def test_fetch_record_can_keep_archives(fake, tmp_path):
    archive = zip_bytes({"x": b"x"})
    serve_record(fake, RID, "1.0.0", {"bundle.zip": archive})
    folder = fetch_record(RID, tmp_path, extract_archives=False)
    assert entries(folder) == ["bundle.zip"]


def test_fetch_record_up_to_date_downloads_nothing(fake, tmp_path):
    (tmp_path / f"{RID}_v1.0.0").mkdir()
    (tmp_path / f"{RID}_v1.0.0" / "a.txt").write_bytes(b"A")
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    assert fetch_record(RID, tmp_path) == tmp_path / f"{RID}_v1.0.0"
    assert fake.calls == [f"{API}/{RID}"]


def test_fetch_record_replaces_old_version(fake, tmp_path):
    old = tmp_path / f"{RID}_v1.0.0"
    old.mkdir()
    (old / "a.txt").write_bytes(b"old")
    serve_record(fake, RID, "1.1.0", {"a.txt": b"new"})
    folder = fetch_record(RID, tmp_path)
    assert folder == tmp_path / f"{RID}_v1.1.0"
    assert (folder / "a.txt").read_bytes() == b"new"
    assert not old.exists()


def test_fetch_record_failed_update_keeps_old_version(fake, sleeps, tmp_path):
    old = tmp_path / f"{RID}_v1.0.0"
    old.mkdir()
    (old / "a.txt").write_bytes(b"old")
    fake.add(f"{API}/{RID}", record(RID, "1.1.0", {"a.txt": b"new"}))
    fake.add(file_url(RID, "a.txt"), b"corrupt")  # fails the checksum
    assert fetch_record(RID, tmp_path) == old
    assert entries(tmp_path) == [f"{RID}_v1.0.0", f"{RID}_v1.0.0/a.txt"]


@pytest.mark.parametrize(
    "failure",
    [
        URLError("offline"),
        http_error(f"{API}/{RID}", 403, b"forbidden"),  # preprocessing#190
        b"not json",
        {"unexpected": "shape"},
    ],
)
def test_fetch_record_uses_local_copy_when_zenodo_fails(
    fake, sleeps, tmp_path, failure
):
    local = tmp_path / f"{RID}_v1.0.0"
    local.mkdir()
    (local / "a.txt").write_bytes(b"A")
    fake.add(f"{API}/{RID}", failure)
    assert fetch_record(RID, tmp_path) == local


def test_fetch_record_without_local_copy_raises_with_details(fake, tmp_path):
    fake.add(f"{API}/{RID}", http_error(f"{API}/{RID}", 403, b'{"message": "blocked"}'))
    with pytest.raises(ZenodoException, match="HTTP 403.*blocked"):  # preprocessing#169
        fetch_record(RID, tmp_path)


def test_fetch_record_failed_first_download_leaves_nothing(fake, sleeps, tmp_path):
    fake.add(f"{API}/{RID}", record(RID, "1.0.0", {"a.txt": b"A", "b.txt": b"B"}))
    fake.add(file_url(RID, "a.txt"), b"A")
    fake.add(file_url(RID, "b.txt"), http_error("b", 500))
    with pytest.raises(ZenodoException):
        fetch_record(RID, tmp_path)
    assert entries(tmp_path) == []


def test_fetch_record_retries_rate_limited_metadata(fake, sleeps, tmp_path):
    fake.add(
        f"{API}/{RID}", http_error(f"{API}/{RID}", 429, headers={"Retry-After": "2"})
    )
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    assert entries(fetch_record(RID, tmp_path)) == ["a.txt"]
    assert len(sleeps) == 1


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", "/evil.txt", "."])
def test_fetch_record_rejects_path_traversal(fake, tmp_path, name):
    serve_record(fake, RID, "1.0.0", {name: b"x"})
    with pytest.raises(ZenodoException, match="Unsafe"):
        fetch_record(RID, tmp_path / "target")
    assert not (tmp_path / "evil.txt").exists()


@pytest.mark.parametrize("name", ["../../evil.txt", "..\\..\\evil.txt", "/evil.txt"])
def test_fetch_record_rejects_zip_slip(fake, tmp_path, name):
    serve_record(fake, RID, "1.0.0", {"bad.zip": zip_bytes({name: b"x"})})
    with pytest.raises(ZenodoException, match="Unsafe"):
        fetch_record(RID, tmp_path / "target")
    assert not (tmp_path / "evil.txt").exists()


def test_zip_with_entry_for_its_root_folder(fake, tmp_path):
    files = {"w.zip": zip_bytes({"./": b"", "./model.pt": b"W"})}
    serve_record(fake, RID, "1.0.0", files)
    assert entries(fetch_record(RID, tmp_path)) == ["model.pt"]


def test_zip_with_backslashes(fake, tmp_path):
    files = {"w.zip": zip_bytes({"fold0\\model.pt": b"W"})}
    serve_record(fake, RID, "1.0.0", files)
    assert entries(fetch_record(RID, tmp_path)) == ["fold0", "fold0/model.pt"]


def test_zip_with_repeated_entry_uses_the_last_one(fake, tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("a.txt", b"old")
        with pytest.warns(UserWarning, match="Duplicate name"):
            z.writestr("a.txt", b"new")
    serve_record(fake, RID, "1.0.0", {"w.zip": buffer.getvalue()})
    assert (fetch_record(RID, tmp_path) / "a.txt").read_bytes() == b"new"


@pytest.mark.parametrize(
    "files",
    [
        {"A.txt": b"1", "a.txt": b"2"},
        {"w.zip": zip_bytes({"A.txt": b"1", "a.txt": b"2"})},
    ],
)
def test_names_differing_in_case_are_never_lost(fake, tmp_path, files):
    (tmp_path / "CASE").touch()
    case_insensitive = (tmp_path / "case").exists()
    serve_record(fake, RID, "1.0.0", files)
    if case_insensitive:  # by default on Windows and macOS
        with pytest.raises(ZenodoException, match="would overwrite"):
            fetch_record(RID, tmp_path)
    else:
        assert entries(fetch_record(RID, tmp_path)) == ["A.txt", "a.txt"]


def test_symlinked_files_of_a_local_copy_are_accepted(fake, logs, tmp_path):
    shared = tmp_path / "shared.txt"
    shared.write_bytes(b"A")
    local = make_folder(tmp_path / f"{RID}_v1.0.0", {})
    try:
        (local / "a.txt").symlink_to(shared)
    except OSError:  # Windows requires a special permission
        pytest.skip("cannot create symlinks")
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    assert fetch_record(RID, tmp_path) == local
    assert fake.calls == [f"{API}/{RID}"]
    assert (local / "a.txt").is_symlink()
    assert logs == []  # no warning about falling back to the local copy


def test_relative_paths_survive_a_directory_change(fake, monkeypatch, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    fake.add(URL, DATA)
    monkeypatch.chdir(tmp_path)
    folder = fetch_record(RID, "weights")
    file = download_file(URL, "w.model")
    monkeypatch.chdir(other)
    assert entries(folder) == ["a.txt"]
    assert file.read_bytes() == DATA
    assert fetch_record(RID, tmp_path / "weights").samefile(folder)


def test_folder_prefix_may_contain_folders(fake, sleeps, tmp_path):
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    folder = fetch_record(RID, tmp_path, folder_prefix="models/weights")
    assert folder == tmp_path / "models" / "weights_v1.0.0"
    zenodo.clear_cache()
    fake.routes = {f"{API}/{RID}": [URLError("offline")]}
    assert fetch_record(RID, tmp_path, folder_prefix="models/weights") == folder


def test_fetch_record_folder_prefix_reuses_existing_folders(fake, tmp_path):
    legacy = tmp_path / "weights_v2.0.0"
    legacy.mkdir()
    (legacy / "model.pt").write_bytes(b"W")
    serve_record(fake, RID, "2.0.0", {"model.pt": b"W"})
    assert fetch_record(RID, tmp_path, folder_prefix="weights") == legacy
    assert fake.calls == [f"{API}/{RID}"]


def test_latest_local_folder_sorts_versions_numerically(tmp_path):
    for version in ["1.9.0", "1.10.0", "beta", "0.1"]:
        (tmp_path / f"{RID}_v{version}").mkdir()
        (tmp_path / f"{RID}_v{version}" / "f").write_bytes(b"")
    (tmp_path / f"{RID}_v2.0.0").mkdir()  # empty folders are ignored
    assert zenodo._latest_local_folder(tmp_path, RID).name == f"{RID}_v1.10.0"


def test_non_numeric_versions_sort_before_numeric_ones(tmp_path):
    for version in ["beta", "2024-01", "0.1"]:
        make_folder(tmp_path / f"{RID}_v{version}", {"f": b""}, marker=True)
    assert zenodo._latest_local_folder(tmp_path, RID).name == f"{RID}_v0.1"
    (tmp_path / f"{RID}_v0.1" / "f").unlink()
    (tmp_path / f"{RID}_v0.1" / zenodo.MARKER_NAME).unlink()
    assert zenodo._latest_local_folder(tmp_path, RID).name == f"{RID}_vbeta"


@pytest.mark.parametrize("name", ["weights_validation", "weights_v2_experiments"])
def test_unrelated_folders_are_not_touched(fake, sleeps, tmp_path, name):
    unrelated = make_folder(tmp_path / name, {"mine.txt": b"M"})
    serve_record(fake, RID, "3.0.0", {"model.pt": b"W"})
    folder = fetch_record(RID, tmp_path, folder_prefix="weights")
    assert folder.name == "weights_v3.0.0"
    assert (unrelated / "mine.txt").read_bytes() == b"M"


@pytest.mark.parametrize(
    "prefix, longer", [("weights", "weights_validation"), ("model", "model_v2")]
)
@pytest.mark.parametrize("longer_first", [True, False])
def test_records_with_similar_prefixes_are_kept_apart(
    fake, sleeps, tmp_path, prefix, longer, longer_first
):
    serve_record(fake, "1", "1.0.0", {"a.txt": b"A"})
    serve_record(fake, "2", "1.0.0", {"b.txt": b"B"})
    records = [("1", longer, "a.txt"), ("2", prefix, "b.txt")]
    if not longer_first:
        records.reverse()
    for record_id, folder_prefix, _ in records:
        fetch_record(record_id, tmp_path, folder_prefix=folder_prefix)
    for _, folder_prefix, name in records:
        assert entries(tmp_path / f"{folder_prefix}_v1.0.0") == [name]


@pytest.mark.parametrize(
    "prefix, longer", [("weights", "weights_validation"), ("model", "model_v2")]
)
def test_record_with_similar_prefix_is_not_a_fallback(
    fake, sleeps, tmp_path, prefix, longer
):
    serve_record(fake, "1", "1.0.0", {"a.txt": b"A"})
    folder = fetch_record("1", tmp_path, folder_prefix=longer)
    fake.routes = {f"{API}/2": [URLError("offline")]}
    with pytest.raises(ZenodoException, match="No complete local copy"):
        fetch_record("2", tmp_path, folder_prefix=prefix)
    assert entries(folder) == ["a.txt"]


def test_unrelated_folder_is_not_a_fallback(fake, sleeps, tmp_path):
    make_folder(tmp_path / "weights_validation", {"mine.txt": b"M"})
    fake.add(f"{API}/{RID}", URLError("offline"))
    with pytest.raises(ZenodoException, match="offline"):
        fetch_record(RID, tmp_path, folder_prefix="weights")


def test_non_numeric_version_is_updated_and_used_offline(fake, sleeps, tmp_path):
    fake.add(f"{API}/{RID}", record(RID, "beta", {"a.txt": b"A"}))
    fake.add(file_url(RID, "a.txt"), b"A", b"new")
    beta = fetch_record(RID, tmp_path)
    zenodo.clear_cache()
    fake.routes[f"{API}/{RID}"] = [URLError("offline")]
    assert fetch_record(RID, tmp_path) == beta
    zenodo.clear_cache()
    fake.routes[f"{API}/{RID}"] = [record(RID, "1.0.0", {"a.txt": b"new"})]
    assert fetch_record(RID, tmp_path).name == f"{RID}_v1.0.0"
    assert not beta.exists()


@pytest.mark.parametrize(
    "leftovers",
    [
        {"w.zip": b"partial", "a.txt": b"A"},  # killed while extracting
        {"a.txt": b""},  # truncated
        {"model.pt": b"W"},  # a.txt is missing
    ],
)
def test_incomplete_legacy_folder_is_repaired(fake, tmp_path, leftovers):
    legacy = make_folder(tmp_path / f"{RID}_v1.0.0", leftovers)
    files = {"w.zip": zip_bytes({"model.pt": b"W"}), "a.txt": b"A"}
    serve_record(fake, RID, "1.0.0", files)
    assert fetch_record(RID, tmp_path) == legacy
    assert entries(tmp_path) == [
        legacy.name,
        f"{legacy.name}/a.txt",
        f"{legacy.name}/model.pt",
    ]
    assert (legacy / "a.txt").read_bytes() == b"A"


def test_incomplete_legacy_folder_is_not_a_fallback(fake, sleeps, tmp_path):
    legacy = make_folder(tmp_path / f"{RID}_v1.0.0", {"a.txt": b""})
    fake.add(f"{API}/{RID}", record(RID, "1.0.0", {"a.txt": b"A"}))
    fake.add(file_url(RID, "a.txt"), http_error("a", 500))
    with pytest.raises(ZenodoException, match="No complete local copy"):
        fetch_record(RID, tmp_path)
    assert entries(tmp_path) == [legacy.name, f"{legacy.name}/a.txt"]


@pytest.fixture
def complete_and_partial(tmp_path):
    """A complete old version next to a newer one that was interrupted."""
    return (
        make_folder(tmp_path / f"{RID}_v1.0.0", {"a.txt": b"old"}),
        make_folder(tmp_path / f"{RID}_v1.1.0", {"a.txt": b""}),
    )


def test_older_version_is_the_fallback_for_an_incomplete_one(
    fake, sleeps, tmp_path, complete_and_partial
):
    complete, _ = complete_and_partial
    fake.add(f"{API}/{RID}", record(RID, "1.1.0", {"a.txt": b"A"}))
    url = file_url(RID, "a.txt")
    fake.add(url, http_error(url, 500))
    assert fetch_record(RID, tmp_path) == complete
    assert (complete / "a.txt").read_bytes() == b"old"


def test_older_version_is_deleted_after_repairing_an_incomplete_one(
    fake, tmp_path, complete_and_partial
):
    complete, partial = complete_and_partial
    serve_record(fake, RID, "1.1.0", {"a.txt": b"A"})
    assert fetch_record(RID, tmp_path) == partial
    assert (partial / "a.txt").read_bytes() == b"A"
    assert not complete.exists()


def test_failed_move_restores_the_replaced_folder(fake, monkeypatch, tmp_path):
    legacy = make_folder(tmp_path / f"{RID}_v1.0.0", {"a.txt": b""})
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    rename = zenodo.Path.rename

    def failing(self, target):
        if ".tmp." in self.name and not self.name.endswith(".old"):
            raise PermissionError("no")
        return rename(self, target)

    monkeypatch.setattr(zenodo.Path, "rename", failing)
    with pytest.raises(ZenodoException):
        fetch_record(RID, tmp_path)
    assert entries(tmp_path) == [legacy.name, f"{legacy.name}/a.txt"]


def test_complete_folder_is_trusted(fake, tmp_path):
    """E.g. if the user deleted files they do not need."""
    make_folder(tmp_path / f"{RID}_v1.0.0", {"b.txt": b"B"}, marker=True)
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A", "b.txt": b"B"})
    fetch_record(RID, tmp_path)
    assert fake.calls == [f"{API}/{RID}"]


def test_concurrently_created_folder_is_used(fake, monkeypatch, tmp_path):
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    folder = tmp_path / f"{RID}_v1.0.0"
    download = zenodo._download_verified

    def slow(*args):
        download(*args)
        make_folder(folder, {"a.txt": b"A", "other": b""}, marker=True)

    monkeypatch.setattr(zenodo, "_download_verified", slow)
    assert fetch_record(RID, tmp_path) == folder
    assert entries(folder) == ["a.txt", "other"]
    assert len(list(tmp_path.iterdir())) == 1


def test_fetch_record_is_cached_per_process(fake, tmp_path):
    serve_record(fake, RID, "1.0.0", {"a.txt": b"A"})
    first = fetch_record(RID, tmp_path)
    second = fetch_record(RID, tmp_path)
    assert first == second
    assert fake.count(f"{API}/{RID}") == 1


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def test_checksum_mismatch_is_retried(fake, tmp_path):
    fake.add(URL, b"corrupt", DATA)
    # The server claims a different checksum than the one of the corrupt bytes.
    dest = download_file(URL, tmp_path / "w", md5=f"md5:{md5(DATA).upper()}")
    assert dest.read_bytes() == DATA


@pytest.fixture(autouse=True)
def corrupt_in_transit(request, monkeypatch):
    """The fake serves ``b"corrupt"`` with the checksum of the real data."""
    original = FakeResponse.__init__

    def init(self, data):
        original(self, data)
        if data == b"corrupt":
            del self.headers["OC-Checksum"]
            self.headers["OC-Checksum"] = f"MD5:{md5(DATA)}"

    monkeypatch.setattr(FakeResponse, "__init__", init)


def test_checksum_mismatch_gives_up(fake, capsys, tmp_path):
    fake.add(URL, b"corrupt")
    with pytest.raises(ZenodoException, match="Checksum mismatch"):
        download_file(URL, tmp_path / "w", md5=md5(DATA))
    assert fake.count(URL) == zenodo.CHECKSUM_RETRIES + 1
    assert entries(tmp_path) == []


def test_checksum_mismatch_not_retried_if_server_file_differs(fake, tmp_path):
    fake.add(URL, b"another file")
    with pytest.raises(ZenodoException, match="Checksum mismatch"):
        download_file(URL, tmp_path / "w", md5=md5(DATA))
    assert fake.count(URL) == 1


def test_checksum_defaults_to_the_one_sent_by_the_server(fake, tmp_path):
    fake.add(URL, b"corrupt")
    with pytest.raises(ZenodoException, match="Checksum mismatch"):
        download_file(URL, tmp_path / "w")


def test_unverifiable_file_is_refused(server, tmp_path):
    server.checksum = False
    with pytest.raises(ZenodoException, match="Cannot verify"):
        download_file(server.url, tmp_path / "w")
    assert entries(tmp_path) == []


def test_record_without_checksum_is_refused(fake, tmp_path):
    data = record(RID, "1.0.0", {"a.txt": b"A"})
    del data["files"][0]["checksum"]
    fake.add(f"{API}/{RID}", data)
    with pytest.raises(ZenodoException, match="no MD5 checksum"):
        fetch_record(RID, tmp_path)


def test_invalid_md5_argument(fake, tmp_path):
    with pytest.raises(ValueError, match="MD5"):
        download_file(URL, tmp_path / "w", md5="abc")
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Interrupted transfers, against a real HTTP server
# ---------------------------------------------------------------------------

BIG = bytes(range(256)) * 4096 * 3  # 3 MiB


class Server:
    """Serves BIG, closing the connection after ``cut`` bytes of a response."""

    def __init__(self):
        self.cuts = []  # one per request; afterwards responses are complete
        self.resumable = True
        self.checksum = True
        self.ranges = []


@pytest.fixture
def server(sleeps):
    state = Server()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requested = self.headers.get("Range")
            state.ranges.append(requested)
            start = 0
            if requested and state.resumable == "416":
                self.send_error(416)
                return
            if requested and state.resumable:
                start = int(requested[len("bytes=") : -1])
                self.send_response(206)
                self.send_header(
                    "Content-Range", f"bytes {start}-{len(BIG) - 1}/{len(BIG)}"
                )
            else:
                self.send_response(200)
                if state.checksum:
                    self.send_header("OC-Checksum", f"MD5:{md5(BIG)}")
            self.send_header("Content-Length", str(len(BIG) - start))
            self.end_headers()
            cut = state.cuts.pop(0) if state.cuts else len(BIG)
            self.wfile.write(BIG[start : start + cut])

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{httpd.server_port}/w"
    yield state
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("known_md5", [md5(BIG), None])
def test_truncated_download_resumes(server, tmp_path, known_md5):
    server.cuts = [1_000_000, 500_000]
    dest = download_file(server.url, tmp_path / "w", md5=known_md5)
    assert dest.read_bytes() == BIG
    assert server.ranges == [None, "bytes=1000000-", "bytes=1500000-"]


@pytest.mark.parametrize("resumable", [False, "416"])
def test_truncated_download_restarts_if_not_resumable(server, tmp_path, resumable):
    server.cuts = [1_000_000]
    server.resumable = resumable
    dest = download_file(server.url, tmp_path / "w", md5=md5(BIG))
    assert dest.read_bytes() == BIG


def test_always_truncated_download_fails(server, sleeps, tmp_path):
    server.cuts = [1000] * 100
    server.resumable = False
    with pytest.raises(ZenodoException, match="connection closed after 1000 of"):
        download_file(server.url, tmp_path / "w", md5=md5(BIG))
    assert len(sleeps) == zenodo.MAX_RETRIES
    assert entries(tmp_path) == []


def test_retries_are_counted_anew_after_progress(server, monkeypatch, tmp_path):
    monkeypatch.setattr(zenodo, "MAX_RETRIES", 1)
    server.cuts = [1_100_000, 1_100_000]  # two interruptions, one retry
    assert download_file(server.url, tmp_path / "w").read_bytes() == BIG


# ---------------------------------------------------------------------------
# Other failures
# ---------------------------------------------------------------------------


@pytest.fixture
def old_copy(fake, tmp_path):
    """Version 1.0.0 exists locally, Zenodo has 1.1.0."""
    old = tmp_path / f"{RID}_v1.0.0"
    old.mkdir()
    (old / "a.txt").write_bytes(b"old")
    serve_record(fake, RID, "1.1.0", {"a.txt": b"new"})
    return old


def disk_full(*args, **kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_disk_full_is_not_retried(fake, sleeps, monkeypatch, tmp_path):
    fake.add(URL, DATA)
    monkeypatch.setattr(zenodo, "open", disk_full, raising=False)
    with pytest.raises(ZenodoException, match="No space left"):
        download_file(URL, tmp_path / "w")
    assert sleeps == []
    assert entries(tmp_path) == []


def test_disk_full_uses_local_copy(old_copy, monkeypatch, tmp_path):
    monkeypatch.setattr(zenodo, "open", disk_full, raising=False)
    assert fetch_record(RID, tmp_path) == old_copy
    assert entries(tmp_path) == [old_copy.name, f"{old_copy.name}/a.txt"]


def test_insufficient_disk_space_detected_before_download(
    old_copy, fake, monkeypatch, tmp_path
):
    usage = type("Usage", (), {"free": 1})
    monkeypatch.setattr(zenodo.shutil, "disk_usage", lambda path: usage)
    assert fetch_record(RID, tmp_path) == old_copy
    assert fake.calls == [f"{API}/{RID}"]


def test_read_only_folder_uses_local_copy(old_copy, tmp_path):
    tmp_path.chmod(0o555)
    try:
        assert fetch_record(RID, tmp_path) == old_copy
    finally:
        tmp_path.chmod(0o755)


def test_corrupt_zip_uses_local_copy(old_copy, fake, tmp_path):
    fake.routes.clear()
    serve_record(fake, RID, "1.1.0", {"a.zip": b"not a zip"})
    assert fetch_record(RID, tmp_path) == old_copy


def test_offline_with_local_copy_gives_up_quickly(fake, sleeps, tmp_path, old_copy):
    fake.routes = {f"{API}/{RID}": [URLError("offline")]}
    assert fetch_record(RID, tmp_path) == old_copy
    assert len(sleeps) == zenodo.UPDATE_CHECK_RETRIES
    assert sum(sleeps) <= zenodo.UPDATE_MAX_WAIT


@pytest.mark.parametrize("retry_after", [None, "60"])
def test_failing_update_gives_up_quickly(fake, sleeps, tmp_path, old_copy, retry_after):
    headers = {"Retry-After": retry_after} if retry_after else {}
    url = file_url(RID, "a.txt")
    fake.routes[url] = [http_error(url, 429, headers=headers)]
    assert fetch_record(RID, tmp_path) == old_copy
    assert fake.count(url) <= zenodo.UPDATE_DOWNLOAD_RETRIES + 1
    assert sum(sleeps) <= zenodo.UPDATE_DOWNLOAD_RETRIES * zenodo.UPDATE_MAX_WAIT


def test_certificate_errors_are_not_retried(fake, sleeps, tmp_path):
    fake.add(URL, URLError(ssl.SSLCertVerificationError("self-signed")))
    with pytest.raises(ZenodoException, match="self-signed"):
        download_file(URL, tmp_path / "w")
    assert sleeps == []


def test_version_cannot_escape_target_dir(fake, tmp_path):
    serve_record(fake, RID, "../../evil", {"a.txt": b"A"})
    folder = fetch_record(RID, tmp_path / "target")
    assert folder.resolve().parent == (tmp_path / "target").resolve()


def test_record_without_version_uses_its_id(fake, tmp_path):
    data = record(RID, "", {"a.txt": b"A"})
    data["id"] = 124
    fake.add(f"{API}/{RID}", data)
    fake.add(file_url(RID, "a.txt"), b"A")
    assert fetch_record(RID, tmp_path).name == f"{RID}_v124"


def test_zip_containing_file_with_its_own_name(fake, tmp_path):
    inner = zip_bytes({"model.pt": b"W"})
    serve_record(fake, RID, "1.0.0", {"w.zip": zip_bytes({"w.zip": inner})})
    assert entries(fetch_record(RID, tmp_path)) == ["model.pt"]


def test_url_with_spaces_is_encoded(fake, tmp_path):
    fake.add("https://zenodo.org/my%20file%20v1", DATA)
    download_file("https://zenodo.org/my file%20v1", tmp_path / "w")


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(zenodo, "_is_interactive", lambda: True)
    monkeypatch.setattr(zenodo, "PROGRESS_INTERVAL", 0)


@pytest.fixture
def logs():
    messages = []
    handler = zenodo.logger.add(messages.append, format="{level} {message}")
    yield messages
    zenodo.logger.remove(handler)


def test_default_output_is_one_line(fake, terminal, logs, capsys, tmp_path):
    files = {"a.bin": b"a" * 600_000, "b.bin": b"b" * 400_000}
    serve_record(fake, RID, "1.0.0", files)
    fetch_record(RID, tmp_path, label="weights")
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.endswith("\n")
    assert "0.6 MB / 1.0 MB" in err and "ETA 0:00:0" in err
    assert err.rstrip().endswith("checksum OK")
    assert all(len(line) < 80 for line in err.split("\r"))
    assert logs == []


def test_success_is_not_reported_on_mismatch(fake, terminal, capsys, tmp_path):
    fake.add(URL, b"corrupt")
    with pytest.raises(ZenodoException):
        download_file(URL, tmp_path / "w", md5=md5(DATA))
    assert "checksum OK" not in capsys.readouterr().err


def test_verbosity_0_only_shows_warnings(
    fake, terminal, sleeps, logs, capsys, tmp_path
):
    fake.add(URL, http_error(URL, 503), DATA)
    download_file(URL, tmp_path / "w", verbosity=0)
    assert len(logs) == 1 and logs[0].startswith("WARNING")
    assert "\r" not in capsys.readouterr().err


def test_verbosity_2_logs_details(fake, logs, tmp_path):
    fake.add(URL, DATA)
    download_file(URL, tmp_path / "w", verbosity=2)
    assert any(f"md5 {md5(DATA)} verified" in message for message in logs)


def test_progress_is_logged_without_terminal(fake, logs, monkeypatch, tmp_path):
    monkeypatch.setattr(zenodo, "_is_interactive", lambda: False)
    monkeypatch.setattr(zenodo, "PROGRESS_LOG_INTERVAL", 0)
    fake.add(URL, DATA)
    download_file(URL, tmp_path / "w")
    assert "100%" in logs[0] and "ETA" in logs[0]
    assert "checksum OK" in logs[-1]
