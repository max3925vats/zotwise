"""The Sunday note, on a store under tmp_path with direct rows. No network, no model."""

import json
from datetime import date

from zotwise.discovery.note import GROUP_OVER, write_note

from sunday_fakes import HIC, add, config, give_up, store

DAY = date(2026, 11, 22)
COUNTS = {"window": ["2026-11-08", "2026-11-22"], "scored": 40, "total": {"above_bar": 12},
          "feeds": {"journal": {"items": 30}, "topic": {"items": 20}}}
LINK = f"[[Literature/Connections/Concepts/{HIC}|{HIC}]]"


def _write(cfg, conn, triaged=5):
    return write_note(cfg, conn, "discovery-20261122T060000Z", DAY, COUNTS, triaged)


def _main(text):
    """The note above the passed-over section."""
    return text.split("## Highest-scored papers triage passed over", 1)[0]


def _sections(text):
    return [line for line in text.splitlines() if line.startswith("## ")]


def test_item_format_byte_for_byte(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper on HIC", doi="10.9/p0", feeds=("topic", "journal"),
              reason="HIC resin screening; matches the HIC hub")
    text = _write(cfg, conn).path.read_text()
    assert (f"- [ ] **Paper on HIC** (J Chromatogr A, 2026). Lee et al. [doi.org/10.9/p0](https://doi.org/10.9/p0) "
            f"<!-- cand_id: {cid} -->\n"
            f"  Why: HIC resin screening; matches the HIC hub. Hubs: {LINK}. Found by: journal, topic.\n") in text
    assert text.count("- [ ] ") == 1 and "\u2014" not in text          # one box per paper, no em dashes


def test_one_author_no_venue_title_only_and_no_hub(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Lone paper", doi="10.9/l", authors=("Roe",), venue=None, abstract=None, hubs=(),
              reason="Near the resin work.", verdict="close")
    text = _write(cfg, conn).path.read_text()
    assert (f"- [ ] **Lone paper** (2026). Roe. [doi.org/10.9/l](https://doi.org/10.9/l) <!-- cand_id: {cid} -->\n"
            "  Why: Near the resin work. Found by: journal. Title only.\n") in text


def test_frontmatter_sections_order_and_empty_sections(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    add(conn, "Only one", doi="10.9/1")
    res = _write(cfg, conn)
    text = res.path.read_text()
    assert res.path == cfg.vault_root / "Literature" / "Discovery" / "2026-11-22 Discovery.md"
    assert text.startswith("---\ntype: discovery\nrun_id: discovery-20261122T060000Z\ndate: 2026-11-22\n"
                           "from: 2026-11-08\nto: 2026-11-22\n---\n# Discovery 2026-11-22\n")
    assert _sections(text) == ["## Read", "## Preprints (not peer reviewed)", "## Could not triage", "## This run"]
    assert text.count("None this week") == 2
    assert ("Found per feed: journal 30, topic 20.\nScored 40, above the bar 12, triaged 5, shown 1.\n"
            "Dates covered: 2026-11-08 to 2026-11-22.\n") in text


def test_sections_by_score_old_verdicts_map_to_read_or_not_and_could_not_triage(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    low = add(conn, "Read low", doi="10.9/cl", score=0.5)
    high = add(conn, "Old close high", doi="10.9/ch", score=0.95, verdict="close")
    add(conn, "Old adjacent", doi="10.9/a", verdict="adjacent")
    pa = add(conn, "Preprint adjacent", doi="10.9/pa", verdict="adjacent", preprint=True, score=0.99)
    pc = add(conn, "Preprint read", doi="10.9/pc", preprint=True, score=0.6)
    pc2 = add(conn, "Preprint close", doi="10.9/pc2", preprint=True, score=0.7, verdict="close")
    add(conn, "Not for us", doi="10.9/n", verdict="not")
    stuck = add(conn, "Stuck one", doi="10.9/s", verdict=None)
    give_up(conn, stuck)
    res = _write(cfg, conn)
    text = res.path.read_text()
    read = text.split("## Read", 1)[1].split("## Preprints", 1)[0]
    assert read.index(f"cand_id: {high} ") < read.index(f"cand_id: {low} ")
    pre = text.split("## Preprints", 1)[1].split("## Could not triage", 1)[0]
    assert pre.index(f"cand_id: {pc2} ") < pre.index(f"cand_id: {pc} ")
    # An old adjacent verdict counts as not: listed only among the passed-over papers.
    assert f"cand_id: {pa} " not in _main(text) and "Old adjacent" not in _main(text)
    stuck_part = text.split("## Could not triage", 1)[1]
    assert "[doi.org/10.9/s](https://doi.org/10.9/s)" in stuck_part
    assert "Why: could not triage: refused by every model." in stuck_part
    assert "Not for us" not in _main(text)
    assert res.counts == {"read": 2, "preprint": 2, "could_not_triage": 1, "top_not": 3}


def test_more_than_15_items_are_grouped_under_hubs(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    for i in range(GROUP_OVER + 1):
        hubs = ("Ion exchange",) if i % 2 else (HIC,)
        add(conn, f"Close {i}", doi=f"10.9/g{i}", score=0.99 - i * 0.01, hubs=hubs if i < GROUP_OVER else ())
    text = _write(cfg, conn).path.read_text()
    close = text.split("## Read", 1)[1].split("## Preprints", 1)[0]
    heads = [line for line in close.splitlines() if line.startswith("### ")]
    assert heads == [f"### {HIC}", "### Ion exchange", "### No hub"]
    hic = close.split(f"### {HIC}", 1)[1].split("### Ion exchange", 1)[0]
    assert hic.index("**Close 0**") < hic.index("**Close 2**")


def test_shown_rows_and_an_already_shown_candidate_is_not_repeated(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    first = add(conn, "First week", doi="10.9/f")
    res = _write(cfg, conn)
    rows = [tuple(r) for r in conn.execute("SELECT cand_id, note_date, section, doi, note_file FROM shown")]
    assert rows == [(first, "2026-11-22", "read", "10.9/f", "Literature/Discovery/2026-11-22 Discovery.md")]
    second = add(conn, "Second run", doi="10.9/s", verdict="close")
    again = _write(cfg, conn)
    assert again.path.name == "2026-11-22 Discovery 2.md" and res.path.exists()
    text = again.path.read_text()
    assert "First week" not in text and f"cand_id: {second} " in text
    assert _write(cfg, conn).path.name == "2026-11-22 Discovery 3.md"


def test_the_newest_triage_row_decides_and_library_papers_are_left_out(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Rejudged", doi="10.9/r")
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, time) VALUES (?,?,?,?,?,?)",
                 (cid, "h2", "not", "no", json.dumps([]), "2026-11-23T00:00:00+00:00"))
    lib = add(conn, "Saved already", doi="10.9/lib")
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (lib,))
    conn.commit()
    text = _write(cfg, conn).path.read_text()
    assert "Rejudged" not in _main(text) and "Saved already" not in text


def test_scholar_alerts_section_placement_and_alert_only_rule(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    adj = add(conn, "Alert old close", doi="10.9/aa", feeds=("scholar_alert",), verdict="close", score=0.99)
    close = add(conn, "Alert read", doi="10.9/ac", feeds=("scholar_alert",), score=0.3)
    both = add(conn, "Alert and journal", doi="10.9/aj", feeds=("journal", "scholar_alert"))
    pre = add(conn, "Alert preprint", doi="10.9/ap", feeds=("scholar_alert",), preprint=True)
    stuck = add(conn, "Stuck one", doi="10.9/s", verdict=None)
    give_up(conn, stuck)
    res = _write(cfg, conn)
    text = res.path.read_text()
    assert _sections(text) == ["## Read", "## Preprints (not peer reviewed)",
                               "## From your Scholar Alerts", "## Could not triage", "## This run"]
    part = text.split("## From your Scholar Alerts", 1)[1].split("## Could not triage", 1)[0]
    # By score (0.99, then the preprint's 0.9, then 0.3); an alert-only preprint stays here.
    assert part.index(f"cand_id: {adj} ") < part.index(f"cand_id: {pre} ") < part.index(f"cand_id: {close} ")
    assert f"cand_id: {both} " not in part
    closed = text.split("## Read", 1)[1].split("## Preprints", 1)[0]
    assert f"cand_id: {both} " in closed and "Found by: journal, scholar_alert." in closed
    assert res.counts["scholar_alert"] == 3


def test_an_unmatched_alert_item_links_its_target_url(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "No DOI alert paper", doi=None, feeds=("scholar_alert",), abstract=None, hubs=(),
              reason="Near the resin work.")
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, resolved_url, cand_id, match) "
                 "VALUES ('t-1-1', 0, '2026-11-20', 'No DOI alert paper', 'https://www.example.org/paper/123', ?, "
                 "'unmatched')", (cid,))
    conn.commit()
    text = _write(cfg, conn).path.read_text()
    assert (f"- [ ] **No DOI alert paper** (J Chromatogr A, 2026). Lee et al. "
            f"[www.example.org](<https://www.example.org/paper/123>) <!-- cand_id: {cid} -->\n"
            "  Why: Near the resin work. Found by: scholar_alert. Title only. No DOI found; from the alert.\n") in text


def test_the_alerts_section_is_left_out_when_empty(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    add(conn, "Only one", doi="10.9/1")
    res = _write(cfg, conn)
    assert "From your Scholar Alerts" not in res.path.read_text() and "scholar_alert" not in res.counts


def test_a_paper_held_for_explore_is_never_listed(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    held = add(conn, "Held paper", doi="10.9/held")
    stuck = add(conn, "Held stuck", doi="10.9/hs", verdict=None)
    give_up(conn, stuck)
    conn.executemany("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')",
                     [(held,), (stuck,)])
    conn.commit()
    text = _write(cfg, conn).path.read_text()
    assert "Held paper" not in text and "Held stuck" not in text


def _items(hubs_per_item):
    from zotwise.discovery.note import Item
    return [Item(cand_id=i, title=f"P{i}", venue=None, year=2026, first_author="Lee", more_authors=False, doi=None,
                 why="w", verdict="read", hubs=hubs, feeds=("topic",), title_only=False, score=None)
            for i, hubs in enumerate(hubs_per_item)]


def test_a_long_section_is_grouped_by_the_concept_map(tmp_path):
    from zotwise.conceptmap.model import Area, ConceptMap, Group
    from zotwise.conceptmap.store import save
    from zotwise.discovery.note import READ, section_lines
    from zotwise.discovery.note_groups import NO_GROUP, map_grouper

    cfg = config(tmp_path)
    cmap = ConceptMap(areas=(Area("sep", "Separations"), Area("other", "Other")),
                      groups=(Group(id="g-a", name="Ion exchange", area="sep"),
                              Group(id="g-b", name="Membranes", area="sep")),
                      hubs={"ion exchange": ("g-a",), "salt gradient": ("g-a",), "ultrafiltration": ("g-b",)})
    save(cfg.map_path, cmap)
    place = map_grouper(cfg)
    assert place is not None
    hubs = [["ultrafiltration"], ["ion exchange", "ultrafiltration", "salt gradient"], ["nothing here"]]
    items = _items([hubs[i % 3] for i in range(GROUP_OVER + 1)])
    lines = section_lines(READ, items, str, place)
    heads = [x for x in lines if x.startswith("#")]
    # Map order (areas, then groups), papers in the group most of their hubs sit in, the rest last.
    assert heads == ["## " + lines[0][3:], "### Separations", "#### Ion exchange", "#### Membranes", f"### {NO_GROUP}"]
    # At or under the bar there are no headings at all.
    assert not [x for x in section_lines(READ, items[:GROUP_OVER], str, place) if x.startswith("###")]


def test_without_a_map_there_is_no_grouper(tmp_path):
    from zotwise.discovery.note_groups import map_grouper
    assert map_grouper(config(tmp_path)) is None
