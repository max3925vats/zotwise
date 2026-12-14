"""Reading ticks read back from the Markdown checklists into `reading_ticks`: hub boxes, `--all-seen`, capital X,
unknown ids refused, and an import repeated with the same file changes nothing."""

import io

from zotwise.discovery.store import open_store, open_store_readonly, store_path
from zotwise.discovery.ticks import import_ticks, parse, stored

from triage_fakes import add_candidates, make_config

CLOSE = """# Papers triage called close

## Hubs in this file

- Hub one (3)
- Hub two (2)

## Hub one (3)

- [x] I went through this whole hub `#hub`

- [x] **Paper A** (2026, J) `#c{a}` ✅ 2026-12-11
  - reason
- [ ] **Paper B** (2026, J) `#c{b}`
- [X] **Paper C** (2026, J) `#c{c}`

## Hub two (2)

- [ ] I went through this whole hub `#hub`

- [x] **Paper D** (2026, J) `#c{d}`
- [ ] **Paper E** (2026, J) `#c{e}`
"""


def _file(tmp_path, text, ids, name="close.md"):
    path = tmp_path / name
    path.write_text(text.format(**dict(zip("abcde", ids))), encoding="utf-8")
    return path


def test_only_papers_under_a_ticked_hub_box_count():
    got = parse(CLOSE.format(a=1, b=2, c=3, d=4, e=5), all_seen=False)
    assert got.ticks == {1: 1, 2: 0, 3: 1}
    assert (got.hubs, got.hubs_done, got.unseen) == (2, 1, 2)


def test_all_seen_counts_every_paper_line():
    got = parse(CLOSE.format(a=1, b=2, c=3, d=4, e=5), all_seen=True)
    assert got.ticks == {1: 1, 2: 0, 3: 1, 4: 1, 5: 0}


def test_import_stores_counts_and_is_idempotent(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 5)
    path = _file(tmp_path, CLOSE, ids)
    conn = open_store(store_path(cfg.data_dir))
    out = io.StringIO()
    assert import_ticks(conn, path, "close-2026-12", False, False, out, now="t1") == 0
    assert "3 papers seen, 2 read, 1 not read" in out.getvalue()
    assert stored(conn, "close-2026-12") == {ids[0]: 1, ids[1]: 0, ids[2]: 1}
    out = io.StringIO()
    assert import_ticks(conn, path, "close-2026-12", False, False, out, now="t2") == 0
    assert "already imported with the same ticks" in out.getvalue()
    assert {r[0] for r in conn.execute("SELECT imported_at FROM reading_ticks")} == {"t1"}
    conn.close()


def test_dry_run_writes_nothing(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 5)
    # Read-only, as the command opens it for a dry run: any write, a CREATE TABLE included, would fail.
    conn = open_store_readonly(store_path(cfg.data_dir))
    out = io.StringIO()
    assert import_ticks(conn, _file(tmp_path, CLOSE, ids), "x", True, True, out) == 0
    assert "would import x (5 papers, 3 read)" in out.getvalue()
    assert stored(conn, "x") == {}
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'reading_ticks'").fetchone()[0] == 0
    conn.close()


def test_a_missing_id_refuses_the_whole_file(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 4)
    conn = open_store(store_path(cfg.data_dir))
    out = io.StringIO()
    assert import_ticks(conn, _file(tmp_path, CLOSE, [*ids, 999999]), "x", True, False, out) == 1
    assert "1 id(s)" in out.getvalue() and "999999" in out.getvalue()
    assert stored(conn, "x") == {}
    conn.close()


def test_a_changed_file_replaces_the_list(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 5)
    conn = open_store(store_path(cfg.data_dir))
    import_ticks(conn, _file(tmp_path, CLOSE, ids), "x", True, False, io.StringIO())
    changed = CLOSE.replace("- [ ] **Paper B**", "- [x] **Paper B**")
    import_ticks(conn, _file(tmp_path, changed, ids), "x", True, False, io.StringIO())
    assert stored(conn, "x")[ids[1]] == 1
    conn.close()
