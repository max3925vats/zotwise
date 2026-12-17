"""The topic list under the specificity rule, and the schema 3 migration from a schema 2 store."""

import json
import sqlite3
from datetime import datetime, timezone

from zotwise.discovery import topics as tp
from zotwise.discovery.library_oa import ids_due
from zotwise.discovery.store import SCHEMA_VERSION, library_openalex_ids, open_store, store_path

NOW = datetime(2026, 11, 22, tzinfo=timezone.utc)


class FakeClient:
    """A JsonClient answering yearly-count requests from a table; records every request."""

    def __init__(self, works: dict) -> None:
        self.works = works
        self.requests = []

    def get(self, url, params):
        self.requests.append((url, dict(params)))
        assert params["group_by"] == "primary_topic.id"
        ids = params["filter"].split(",")[0].split(":", 1)[1].split("|")
        return {"group_by": [{"key": f"https://openalex.org/{t}", "count": self.works[t]}
                             for t in ids if t in self.works]}


def _library(conn, held: dict) -> list:
    """Library topic rows: `held` topic -> how many library papers have it as primary. Returns the items."""
    items, rows = [], []
    for topic, n in held.items():
        for i in range(n):
            doi = f"10.9/{topic.lower()}-{i}"      # stored DOIs are lower case
            items.append({"doi": doi})
            rows.append((doi, topic, f"Topic {topic}", NOW.isoformat(), f"W{topic}{i}"))
    conn.executemany("INSERT INTO library_topics (doi, topic_id, topic_name, fetched_at, openalex_id) "
                     "VALUES (?,?,?,?,?)", rows)
    conn.commit()
    return items


def test_ratio_rule_drops_a_broad_topic_and_keeps_a_specific_one(tmp_path):
    conn = open_store(store_path(tmp_path))
    # Broad: 23 library papers in 15,000 works a year (1.53 per 1,000, dropped); specific: 6 in 1,000 (kept).
    items = _library(conn, {"T1": 23, "T2": 6, "T3": 4, "T4": 5})
    client = FakeClient({"T1": 15000, "T2": 1000})       # T4 had no works this year: OpenAlex leaves it out
    topics, requests = tp.compute_topic_list(client, conn, items, NOW)
    by_id = {t["id"]: t for t in topics}
    assert set(by_id) == {"T1", "T2", "T4"}               # T3 is held by fewer than 5 papers
    assert by_id["T1"] == {"id": "T1", "name": "Topic T1", "papers": 23, "works_365": 15000, "ratio": 1.53,
                           "kept": False}
    assert by_id["T2"]["ratio"] == 6.0 and by_id["T2"]["kept"]
    assert by_id["T4"]["ratio"] is None and not by_id["T4"]["kept"]
    assert requests == 1
    url, params = client.requests[0]
    assert params["filter"] == "primary_topic.id:T1|T2|T4,from_publication_date:2025-11-22"
    stored = tp.latest_topic_list(conn)
    assert stored.rule == tp.TOPIC_RULE and [t["id"] for t in stored.kept] == ["T2"]
    assert not tp.topic_list_due(conn, len(items))
    conn.close()


def test_yearly_counts_go_ten_topics_a_call():
    client = FakeClient({f"T{i}": 10 for i in range(23)})
    works, requests = tp.yearly_works(client, [f"T{i}" for i in range(23)], NOW)
    assert requests == 3 and works["T22"] == 10
    assert [len(p["filter"].split(",")[0].split("|")) for _, p in client.requests] == [10, 10, 3]


def test_a_list_from_the_count_rule_is_stale_and_recomputed(tmp_path):
    conn = open_store(store_path(tmp_path))
    items = _library(conn, {"T1": 5, "T2": 5})
    # What the count rule stored: kept topics only, no counts, no rule.
    conn.execute("INSERT INTO topic_lists (computed_at, library_size, topics) VALUES (?,?,?)",
                 ("2026-11-21T00:00:00+00:00", len(items),
                  json.dumps([{"id": "T1", "name": "Topic T1", "papers": 5}, {"id": "T2", "name": "Topic T2", "papers": 5}])))
    conn.commit()
    old = tp.latest_topic_list(conn)
    assert old.rule is None and [t["id"] for t in old.kept] == ["T1", "T2"]
    assert tp.topic_list_due(conn, len(items))
    assert any("older rule" in line for line in tp.topics_lines(old))
    got = tp.ensure_topic_list(FakeClient({"T1": 100000, "T2": 500}), conn, items, NOW)
    assert got.recomputed and got.ids == ["T2"]
    # A recomputation whose counts fail keeps the stored list and says why.
    conn.execute("UPDATE topic_lists SET rule = 1")
    conn.commit()

    class Down(FakeClient):
        def get(self, url, params):
            return None

    kept = tp.ensure_topic_list(Down({}), conn, items, NOW)
    assert not kept.recomputed and kept.ids == ["T2"] and "yearly counts failed" in kept.note
    conn.close()


def test_topics_lines_show_counts_and_kept_or_dropped(tmp_path):
    conn = open_store(store_path(tmp_path))
    items = _library(conn, {"T1": 23, "T2": 6})
    tp.compute_topic_list(FakeClient({"T1": 15000, "T2": 1000}), conn, items, NOW)
    lines = tp.topics_lines(tp.latest_topic_list(conn))
    assert lines[0] == "Topic list of 2026-11-22 (rule 2): 1 kept of 2 topics held by 5 or more library papers"
    assert lines[2].split() == ["T1", "23", "15000", "1.53", "dropped", "Topic", "T1"]
    assert lines[3].split() == ["T2", "6", "1000", "6.00", "kept", "Topic", "T2"]
    conn.close()


# Migration from a schema 2 store

V2 = """
CREATE TABLE candidates (cand_id INTEGER PRIMARY KEY, doi TEXT UNIQUE, openalex_id TEXT, title TEXT, abstract TEXT,
    venue TEXT, issns TEXT, year INTEGER, pub_date TEXT, authors TEXT, work_type TEXT, is_preprint INTEGER,
    abstract_source TEXT, title_only INTEGER, first_seen TEXT, last_seen TEXT, in_library INTEGER, title_key TEXT);
CREATE TABLE library_topics (doi TEXT PRIMARY KEY, topic_id TEXT, topic_name TEXT, fetched_at TEXT);
CREATE TABLE topic_lists (computed_at TEXT PRIMARY KEY, library_size INTEGER, topics TEXT);
INSERT INTO candidates (doi, title, title_only, in_library) VALUES ('10.1/c', 'A candidate', 1, 0);
INSERT INTO library_topics VALUES ('10.1/a', 'T1', 'Topic', '2026-11-21T00:00:00+00:00');
INSERT INTO library_topics VALUES ('10.1/b', NULL, NULL, '2026-11-21T00:00:00+00:00');
INSERT INTO topic_lists VALUES ('2026-11-21T00:00:00+00:00', 2, '[{"id": "T1", "name": "Topic", "papers": 5}]');
PRAGMA user_version = 2;
"""


def test_migration_from_a_version_2_store(tmp_path):
    path = store_path(tmp_path)
    path.parent.mkdir(parents=True)
    raw = sqlite3.connect(path)
    raw.executescript(V2)
    raw.close()
    conn = open_store(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}
    assert {"library_cites", "enriched_at"} <= cols
    assert "openalex_id" in {r[1] for r in conn.execute("PRAGMA table_info(library_topics)")}
    assert "rule" in {r[1] for r in conn.execute("PRAGMA table_info(topic_lists)")}
    assert conn.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == 0
    row = conn.execute("SELECT library_cites, enriched_at, title FROM candidates").fetchone()
    assert tuple(row) == (None, None, "A candidate")
    # Every library row lacks its ID, so both are asked again; the stored topic list is stale.
    items = [{"doi": "10.1/a"}, {"doi": "10.1/b"}]
    assert ids_due(conn, items, NOW) == ["10.1/a", "10.1/b"]
    assert library_openalex_ids(conn, items) == set()
    assert tp.topic_list_due(conn, 2)
    conn.close()
    open_store(path).close()     # reopening changes nothing


def test_an_excluded_topic_is_not_followed_and_is_marked(tmp_path):
    conn = open_store(store_path(tmp_path))
    items = _library(conn, {"T1": 23, "T2": 6, "T3": 8})
    tp.compute_topic_list(FakeClient({"T1": 1000, "T2": 1000, "T3": 1000}), conn, items, NOW)
    stored = tp.latest_topic_list(conn)
    assert tp.followed_ids(stored.topics, {"T2"}) == ["T1", "T3"]
    assert tp.ensure_topic_list(FakeClient({}), conn, items, NOW, frozenset({"T2"})).ids == ["T1", "T3"]
    lines = tp.topics_lines(stored, frozenset({"T2", "T404"}))
    assert lines[0].endswith("2 kept of 3 topics held by 5 or more library papers; 1 excluded by topic_exclude")
    assert [line.split()[4] for line in lines[2:]] == ["kept", "kept", "excluded"]
    conn.close()


def test_plain_topics_reads_the_store_read_only_and_takes_no_lock(tmp_path, monkeypatch):
    # A chat may run plain `discovery topics`: it must neither wait on a run's lock nor open the store for writing.
    import io
    from zotwise.config import Config
    from zotwise.discovery import command
    from zotwise.lock import DISCOVERY, locks
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}', encoding="utf-8")
    conn = open_store(store_path(cfg.data_dir))
    items = _library(conn, {"T1": 23, "T2": 6})
    tp.compute_topic_list(FakeClient({"T1": 15000, "T2": 1000}), conn, items, NOW)
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(command, "open_store", lambda *a, **k: (_ for _ in ()).throw(AssertionError("opened rw")))
    before = store_path(cfg.data_dir).read_bytes()
    out = io.StringIO()
    with locks(cfg.data_dir, (DISCOVERY,), "a discovery run", lambda m: None):
        assert command.discovery_main(["topics"], out) == 0
    assert "Topic list of 2026-11-22" in out.getvalue()
    assert store_path(cfg.data_dir).read_bytes() == before
    # It reads only, as `discovery status` and `backlog status` do: no run log.
    runs = cfg.data_dir / "logs" / "runs"
    assert not runs.exists() or not any(runs.iterdir()), list(runs.iterdir())
    assert "Log: " not in out.getvalue()


def test_plain_topics_with_no_store_says_so_on_stderr(tmp_path, monkeypatch, capsys):
    # An error line, so it goes to stderr with exit 1, as the same message from `--recompute` does.
    from zotwise.config import Config
    from zotwise.discovery import command
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}', encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    assert command.discovery_main(["topics"]) == 1
    got = capsys.readouterr()
    assert "No topic list stored yet" not in got.out, got.out
    assert "No topic list stored yet" in got.err
