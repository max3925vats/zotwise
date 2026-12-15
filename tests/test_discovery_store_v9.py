"""Store version 9: the `findpapers_seeds` table."""

from zotwise.discovery.store import SCHEMA_VERSION, open_store, store_path


def test_a_new_store_is_created_with_findpapers_seeds(tmp_path):
    conn = open_store(store_path(tmp_path))
    # A new store opens at the current version, which carries the table.
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(findpapers_seeds)")]
    assert cols == ["doi", "feed", "last_ok", "found"]
    pk = [r["name"] for r in sorted(conn.execute("PRAGMA table_info(findpapers_seeds)"), key=lambda r: r["pk"])
          if r["pk"]]
    assert pk == ["doi", "feed"]


def test_a_version_8_store_opens_at_the_current_version_with_its_rows_kept(tmp_path):
    path = store_path(tmp_path)
    conn = open_store(path)
    conn.execute("DROP TABLE findpapers_seeds")
    conn.execute("PRAGMA user_version = 8")
    conn.execute("INSERT INTO candidates (cand_id, title, doi) VALUES (1, 'Kept', '10.1/kept')")
    conn.execute("INSERT INTO s2_ids (doi, paper_id, fetched_at) VALUES ('10.1/kept', 'P1', 't')")
    conn.commit()
    conn.close()
    conn = open_store(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM findpapers_seeds").fetchone()[0] == 0
    assert tuple(conn.execute("SELECT cand_id, doi FROM candidates").fetchone()) == (1, "10.1/kept")
    assert tuple(conn.execute("SELECT doi, paper_id FROM s2_ids").fetchone()) == ("10.1/kept", "P1")
