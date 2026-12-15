"""The list of a session's writes outside its folder names each target once, a write that named no path included."""

from types import SimpleNamespace

from zotwise.ingest.tools import writes_outside


def test_writes_with_no_path_are_listed_once(tmp_path):
    t = SimpleNamespace(writes=[None, "", "/elsewhere/a.json", None, "/elsewhere/a.json"])
    assert writes_outside(t, tmp_path) == ["(no path)", "/elsewhere/a.json"]
