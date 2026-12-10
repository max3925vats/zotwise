"""The conftest data/ guard records reads under data/ and ignores everything else."""

import pytest

from conftest import DATA_DIR, DATA_READS


def test_guard_records_an_open_under_data(tmp_path):
    target = DATA_DIR / "no_such_file_for_guard_test.json"
    with pytest.raises(FileNotFoundError):
        open(target)
    # The audit event fires before the open fails, so even a missing file is caught.
    assert str(target) in DATA_READS
    DATA_READS.clear()   # this test read data/ on purpose; keep the autouse check green


@pytest.mark.parametrize("touch", [
    lambda d: __import__("sqlite3").connect(d / "no_such_dir" / "x.sqlite"),
    lambda d: __import__("os").mkdir(d / "no_such_dir" / "sub"),
    lambda d: __import__("os").rename(d / "no_such_file", d / "no_such_file.2"),
    lambda d: __import__("os").replace(d / "no_such_file", d / "no_such_file.2"),
    lambda d: __import__("os").remove(d / "no_such_file"),
    lambda d: __import__("os").rmdir(d / "no_such_dir"),
    lambda d: __import__("shutil").rmtree(d / "no_such_dir"),
], ids=["sqlite", "mkdir", "rename", "replace", "remove", "rmdir", "rmtree"])
def test_guard_records_writes_that_do_not_go_through_open(touch):
    """TF-11. Every call here fails on a missing path, after its audit event has fired."""
    with pytest.raises(Exception):
        touch(DATA_DIR)
    assert any(r.startswith(str(DATA_DIR)) for r in DATA_READS)
    DATA_READS.clear()


def test_guard_ignores_reads_elsewhere(tmp_path):
    (tmp_path / "x.txt").write_text("x")
    (tmp_path / "x.txt").read_text()
    list(tmp_path.iterdir())
    assert DATA_READS == []


def test_guard_refuses_sockets_and_subprocesses():
    import socket
    import subprocess
    from conftest import NetworkUsed
    with pytest.raises(NetworkUsed):
        socket.create_connection(("api.crossref.org", 443), timeout=1)   # refused at the DNS lookup
    with pytest.raises(NetworkUsed):
        socket.socket().connect(("192.0.2.1", 443))                       # refused at connect
    with pytest.raises(AssertionError, match="subprocess"):
        subprocess.run(["true"])


ALERT_FIXTURES = DATA_DIR / "discovery" / "alert_fixtures"


@pytest.mark.reads_alert_fixtures
def test_the_marker_exempts_reads_of_alert_fixtures_only():
    with pytest.raises(FileNotFoundError):
        open(ALERT_FIXTURES / "no_such_fixture_for_guard_test.eml", "rb")
    with pytest.raises(FileNotFoundError):
        list((ALERT_FIXTURES / "no_such_dir").iterdir())
    assert DATA_READS == []


@pytest.mark.reads_alert_fixtures
@pytest.mark.parametrize("touch", [
    lambda: open(DATA_DIR / "no_such_file_for_guard_test.json"),
    lambda: open(DATA_DIR / "discovery" / "no_such_file_for_guard_test.sqlite"),
    lambda: open(ALERT_FIXTURES / ".." / "no_such_file_for_guard_test.sqlite"),
    lambda: open(DATA_DIR / "discovery" / "alert_fixtures_not_really" / "x.eml"),
    lambda: list((DATA_DIR / "no_such_dir_for_guard_test").iterdir()),
    lambda: open(ALERT_FIXTURES / "no_such_dir" / "x.eml", "wb"),
    lambda: open(ALERT_FIXTURES / "no_such_dir" / "x.eml", "r+b"),
    lambda: __import__("os").mkdir(ALERT_FIXTURES / "no_such_dir" / "sub"),
    lambda: __import__("sqlite3").connect(ALERT_FIXTURES / "no_such_dir" / "x.sqlite"),
], ids=["data-root", "discovery", "dotdot", "lookalike-dir", "listdir", "write", "read-write", "mkdir", "sqlite"])
def test_the_marker_still_records_every_other_data_touch(touch):
    with pytest.raises(Exception):
        touch()
    assert DATA_READS, "the guard let a data/ touch through under the alert-fixtures marker"
    DATA_READS.clear()   # touched on purpose; keep the autouse check green


def test_without_the_marker_alert_fixture_reads_are_recorded():
    with pytest.raises(FileNotFoundError):
        open(ALERT_FIXTURES / "no_such_fixture_for_guard_test.eml", "rb")
    assert DATA_READS
    DATA_READS.clear()
