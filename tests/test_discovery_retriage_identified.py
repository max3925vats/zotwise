"""Papers judged `not` under paper-triage 0.3.0 while flagged as having no identifier, though they had one
other than a DOI, are made due once more, once; a paper with no identifier at all is not."""

from zotwise.discovery.store import SCHEMA_VERSION, Candidate, open_store, store_path, upsert
from zotwise.discovery.triage.store import ensure_tables

from triage_fakes import NOW


def _paper(conn, title, doi=None, **ids):
    cid = upsert(conn, Candidate(title=title, doi=doi), "journal", "0021-9673", "run0", NOW)
    for col, value in ids.items():
        conn.execute(f"UPDATE candidates SET {col} = ? WHERE cand_id = ?", (value, cid))
    return cid


def _judge(conn, cid, verdict="not", version="0.3.0"):
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, time, skill_version) "
                 "VALUES (?, 'h', ?, 'no identifier', 't', ?)", (cid, verdict, version))


def test_wrongly_flagged_papers_are_due_once_more_and_only_once(tmp_path):
    path = store_path(tmp_path)
    conn = open_store(path)
    ensure_tables(conn)
    arxiv = _paper(conn, "An arXiv paper", arxiv_id="2601.01234")
    isbn = _paper(conn, "A book", isbn="9780123456789")
    linked = _paper(conn, "A PubMed link")
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, resolved_url, cand_id) VALUES ('m', 0, ?, ?)",
                 ("https://pubmed.ncbi.nlm.nih.gov/41234567/", linked))
    bare = _paper(conn, "No identifier")
    with_doi = _paper(conn, "A DOI paper", doi="10.9/x")
    older = _paper(conn, "Judged by 0.2.1", pmid="41234567")
    read = _paper(conn, "Read anyway", arxiv_id="2601.09999")
    for cid in (arxiv, isbn, linked, bare, with_doi):
        _judge(conn, cid)
    _judge(conn, older, version="0.2.1")
    _judge(conn, read, verdict="read")
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()

    conn = open_store(path)
    left = {r[0] for r in conn.execute("SELECT cand_id FROM triage")}
    assert left == {bare, with_doi, older, read}
    moved = {r[0] for r in conn.execute("SELECT cand_id FROM triage_superseded")}
    assert moved == {arxiv, isbn, linked}
    assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
    # Judged `not` again: the step has run, so the paper stays judged.
    _judge(conn, arxiv)
    conn.commit()
    conn.close()
    conn = open_store(path)
    assert arxiv in {r[0] for r in conn.execute("SELECT cand_id FROM triage")}
    conn.close()

