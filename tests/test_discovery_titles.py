"""Titles as plain text from every record builder,
and the one-time local `discovery enrich --refresh titles`."""

from datetime import datetime, timezone

from zotwise.discovery.findpapers_feed import to_candidate
from zotwise.discovery.records import from_crossref, from_europepmc, from_openalex, from_semanticscholar, title_text
from zotwise.discovery.store import Candidate, open_store, store_path, title_key, upsert
from zotwise.discovery.title_refresh import refresh_titles, summary_lines

from test_discovery_findpapers import paper

MATHML = ('Removal of <mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML"><mml:msub>\n  <mml:mi>CO</mml:mi>\n'
          '  <mml:mn>2</mml:mn>\n</mml:msub><mml:annotation encoding="application/x-tex">CO_2</mml:annotation>'
          '</mml:math> by membranes')
JATS = "Binding of IgG<jats:sub>1</jats:sub> to <jats:italic>Protein A</jats:italic> at 10<sup>-3</sup> M &amp; pH 7"


def test_mathml_and_jats_titles_come_out_as_plain_text():
    assert title_text(MATHML) == "Removal of CO2 by membranes"
    assert title_text(JATS) == "Binding of IgG1 to Protein A at 10-3 M & pH 7"
    assert title_text("H<sub>2</sub>O transport") == "H2O transport"


def test_a_clean_title_is_unchanged_byte_for_byte():
    for clean in ("Continuous chromatography: a review", "Yields with p < 0.05 and fold > 2 in CHO cells",
                  "R&D on resins", "Ünïcode ß titles stay"):
        assert title_text(clean) == clean
    assert title_text("  spaced   title ") == "spaced title"      # as the builders already collapsed it
    assert title_text("") is None and title_text(None) is None


def test_every_builder_gives_plain_titles():
    assert from_crossref({"title": [JATS], "DOI": "10.1/a"}).title == title_text(JATS)
    assert from_openalex({"id": "https://openalex.org/W1", "title": MATHML}).title == "Removal of CO2 by membranes"
    assert from_europepmc({"title": "H<sub>2</sub>O transport.", "doi": "10.1/b"}).title == "H2O transport"
    assert from_semanticscholar({"title": "Binding of IgG<sub>1</sub>", "externalIds": {"DOI": "10.1/c"}}).title == \
        "Binding of IgG1"
    assert to_candidate(paper(title="H<sub>2</sub>O transport")).title == "H2O transport"


def test_the_refresh_cleans_titles_recomputes_keys_and_reports_collisions_without_merging(tmp_path):
    conn = open_store(store_path(tmp_path))
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    authors = ({"family": "Lee", "given": "Ann"},)
    plain = upsert(conn, Candidate(title="H2O transport", doi="10.1/p", authors=authors), "journal", "x", "r", now)
    marked = upsert(conn, Candidate(title="H2O-x", doi="10.1/m", authors=authors), "journal", "x", "r", now)
    clean = upsert(conn, Candidate(title="Clean title", doi="10.1/c", authors=authors), "journal", "x", "r", now)
    # A title stored before the builders cleaned titles.
    conn.execute("UPDATE candidates SET title = ?, title_key = ? WHERE cand_id = ?",
                 ("H<sub>2</sub>O transport", "old", marked))
    conn.commit()
    stats = refresh_titles(conn)
    assert (stats.checked, stats.changed) == (3, 1)
    rows = {r["cand_id"]: r for r in conn.execute("SELECT * FROM candidates")}
    assert rows[marked]["title"] == "H2O transport"
    assert rows[marked]["title_key"] == title_key("H2O transport", "Lee") == rows[plain]["title_key"]
    assert stats.collisions == {rows[plain]["title_key"]: [plain, marked]}
    assert rows[clean]["title"] == "Clean title" and len(rows) == 3           # nothing merged
    assert "1 cleaned; 1 title keys now shared" in summary_lines(stats, False)[0]
    assert refresh_titles(conn).changed == 0                                    # a second pass changes nothing
