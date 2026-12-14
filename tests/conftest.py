"""Shared test helpers: hand-written Zotero snapshot items in the inventory.json item shape.

Also the network and subprocess guard: no test opens a socket or starts a process (Crossref,
OpenAlex and claude are always faked), so any attempt fails the test. And the data/ guard: data/ is untracked, so a test that reads it passes on this machine and
skips or fails on a fresh clone. Every open, listdir or scandir under data/ fails the test, and so does
every write that bypasses open: an sqlite connection, mkdir, rename or replace, remove, rmdir, rmtree.
One exemption: a test marked `reads_alert_fixtures` may read (open read-only, list) inside
data/discovery/alert_fixtures/, where the opt-in real Scholar Alert fixtures live; every other touch of data/,
and any write there, still fails it.
"""

import dataclasses
import hashlib
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from zotwise.config import REPO_ROOT
from zotwise.render.paths import DEFAULT_LAYOUT

from ingest_fakes import system_temp_for

# joblib (under scikit-learn) counts physical cores by running sysctl or lscpu, which the subprocess guard below
# refuses; with this set it uses the number given and starts no process.
os.environ.setdefault("LOKY_MAX_CPU_COUNT", "1")


def pytest_collection_modifyitems(config, items):
    """A test marked macos_only is skipped off macOS (the CI runs on Linux)."""
    if sys.platform == "darwin":
        return
    skip = pytest.mark.skip(reason="needs macOS")
    for item in items:
        if item.get_closest_marker("macos_only"):
            item.add_marker(skip)


# The sparse-hub rule off: every hub in HUB_DIR whatever its paper count. For tests about other hub
# rules, whose small corpora would otherwise put every hub in the sparse folder.
FLAT = dataclasses.replace(DEFAULT_LAYOUT, sparse_below=0)

DATA_DIR = (REPO_ROOT / "data").resolve()
# Paths under data/ touched during the current test; the autouse fixture checks and clears it.
DATA_READS: List[str] = []
_AUDITED = ("open", "os.listdir", "os.scandir", "sqlite3.connect", "os.mkdir", "os.rename", "os.remove",
            "os.rmdir", "shutil.rmtree")
# Events whose second argument is a path too (os.replace raises os.rename).
_TWO_PATHS = ("os.rename",)
# The only folder a marked test may read; set by the guard fixture for that test, empty otherwise.
ALERT_FIXTURES_DIR = DATA_DIR / "discovery" / "alert_fixtures"
_EXEMPT: List[Path] = []
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _under_data(target: Any) -> bool:
    """True when an audited path argument points into data/ (file descriptors are ignored)."""
    if not isinstance(target, (str, bytes, os.PathLike)):
        return False
    path = Path(os.fsdecode(target))
    try:
        return Path(os.path.abspath(path)).resolve().is_relative_to(DATA_DIR)
    except (OSError, ValueError):
        return False


def _read_only(event: str, args: Tuple[Any, ...]) -> bool:
    """Whether the event only reads: a listing, or an open whose mode (io.open) or flags (os.open) cannot write."""
    if event in ("os.listdir", "os.scandir"):
        return True
    if event != "open" or len(args) < 3:
        return False
    mode, flags = args[1], args[2]
    if isinstance(mode, str):
        return not any(c in mode for c in "wax+")
    return isinstance(flags, int) and not flags & _WRITE_FLAGS


def _exempt(event: str, args: Tuple[Any, ...], target: Any) -> bool:
    """A read inside an exempted folder; the path is resolved first, so `..` cannot step out of it."""
    if not _EXEMPT or not _read_only(event, args):
        return False
    path = Path(os.path.abspath(Path(os.fsdecode(target)))).resolve()
    return any(path.is_relative_to(d) for d in _EXEMPT)


def _audit(event: str, args: Tuple[Any, ...]) -> None:
    # Audit hooks see every file open in the process, which is the only way to catch a read
    # buried inside production code a test calls, not just in the test body.
    if event not in _AUDITED or not args:
        return
    for target in args[:2] if event in _TWO_PATHS else args[:1]:
        if _under_data(target) and not _exempt(event, args, target):
            DATA_READS.append(os.fsdecode(target))


sys.addaudithook(_audit)


@pytest.fixture(autouse=True)
def _fresh_hosts():
    """The HTTP layer keeps per-host state for the whole process (a 429's halving, a Crossref block); each
    test starts clean, and its rate limiter never really sleeps."""
    from zotwise.net import reset_hosts
    reset_hosts(sleep=lambda s: None)
    yield
    reset_hosts()


@pytest.fixture(autouse=True)
def _no_data_reads(request):
    DATA_READS.clear()
    # Only a test that opts in with the marker gets the exemption, and only for its own run.
    _EXEMPT[:] = [ALERT_FIXTURES_DIR] if request.node.get_closest_marker("reads_alert_fixtures") else []
    try:
        yield
    finally:
        _EXEMPT.clear()
    reads, DATA_READS[:] = list(DATA_READS), []
    if reads:
        pytest.fail(f"test read under data/ (untracked, absent on a fresh clone): {reads}")


def fake_sha256(seed: str) -> str:
    """A stable, distinct hash for a fake attachment, as the inventory records for every PDF it reads."""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def zotero_item(key: str, title: str, authors: List[Tuple[str, str]], year: Optional[int],
                item_type: str = "journalArticle", attachment_key: Optional[str] = "ATT00001",
                **fields: Any) -> Dict[str, Any]:
    """One snapshot item; `authors` are (first, last) pairs, all of creator type author."""
    # Every field the inventory writes (zotero/inventory.py, zotero/files.py), so code that filters on any of
    # them (eligibility keeps only attachments that exist) sees what a real snapshot gives it.
    sha = fake_sha256(attachment_key) if attachment_key is not None else None
    item: Dict[str, Any] = {
        "item_key": key, "version": 1, "item_type": item_type, "title": title,
        "first_author": ({"last": authors[0][1], "first": authors[0][0], "creator_type": "author"}
                         if authors else None),
        "creators": [{"type": "author", "name": f"{last}, {first}", "first": first, "last": last}
                     for first, last in authors],
        "date": str(year) if year is not None else "", "year": year,
        "doi": None, "doi_source": None,
        "publication_title": None, "book_title": None, "proceedings_title": None, "institution": None,
        "tags": [], "abstract": None,
        "collections": [], "date_added": "2026-01-05T09:00:00Z", "date_modified": "2026-01-05T09:00:00Z",
        "attachments": [] if attachment_key is None else [
            {"attachment_key": attachment_key, "zotero_version": 1, "link_mode": "imported_file",
             "content_type": "application/pdf", "filename": "paper.pdf",
             "path": f"/Zotero/storage/{attachment_key}/paper.pdf", "path_source": "storage/<key>/<filename>", "is_pdf": True,
             "exists": True, "size": 1024, "mtime_ns": 1, "sha256": sha, "starts_with_pdf": True,
             "mime_wrapped": False, "sha256_read": sha}],
    }
    item.update(fields)
    return item


class NetworkUsed(RuntimeError):
    """Not an OSError on purpose: urllib wraps OSError as URLError and would retry it quietly."""


_LOOPBACK = ("127.0.0.1", "::1", "localhost")


def _loopback(address) -> bool:
    # A local refused-port test reaches the loopback interface only; that is not the network.
    return isinstance(address, tuple) and str(address[0]) in _LOOPBACK


@pytest.fixture(autouse=True)
def _no_network_or_subprocess(monkeypatch):
    real_connect, real_connect_ex, real_getaddrinfo = (socket.socket.connect, socket.socket.connect_ex,
                                                      socket.getaddrinfo)

    def connect(self, address, *args, **kwargs):
        if not _loopback(address):
            raise NetworkUsed(f"a test tried to open a socket to {address}")
        return real_connect(self, address, *args, **kwargs)

    def connect_ex(self, address, *args, **kwargs):
        if not _loopback(address):
            raise NetworkUsed(f"a test tried to open a socket to {address}")
        return real_connect_ex(self, address, *args, **kwargs)

    def getaddrinfo(host, *args, **kwargs):
        # A DNS lookup is itself a network request.
        if str(host) not in _LOOPBACK:
            raise NetworkUsed(f"a test tried to resolve {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    def refuse_process(*args, **kwargs):
        raise AssertionError(f"a test tried to start a subprocess: {args[:1]}")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(subprocess, "Popen", refuse_process)


@pytest.fixture(autouse=True)
def _session_settings():
    """Each command sets how sessions run for the process; a test never inherits another's."""
    from zotwise import sessions
    from zotwise.ingest.protected import forget_writes
    sessions.configure(sessions.Settings())
    forget_writes()
    yield
    sessions.configure(sessions.Settings())
    forget_writes()


@pytest.fixture()
def verbose():
    """--verbose for one test, as cli.main sets it: the full lists and tables instead of a few examples."""
    from zotwise import console
    token = console._verbose.set(True)
    yield
    console._verbose.reset(token)


@pytest.fixture(autouse=True)
def _output_flags():
    """cli.main remembers --verbose and --quiet for the process; a test never inherits another's."""
    from zotwise import console
    verbose, quiet = console._verbose.set(False), console._quiet.set(False)
    yield
    console._verbose.reset(verbose)
    console._quiet.reset(quiet)


@pytest.fixture(autouse=True)
def _system_temp(tmp_path, monkeypatch):
    """Model sessions run under the system temp folder. Each test gets its own, beside its tmp_path, so no test
    writes to the real one and a fake session can find the test's data folder from its working folder."""
    folder = system_temp_for(tmp_path)
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
