"""`zotwise check calibrate` on a tiny fixture corpus. Read only: both databases are
opened with mode=ro, and only data/checks/calibration.md and calibration.tsv are written."""

import dataclasses
import hashlib
import io
import json
import random
import sqlite3

import pytest

from zotwise.checks import calibrate as cal_mod
from zotwise.checks.calibrate import ALTERED, Case, alter, open_ro, run_calibration
from zotwise.checks.calibrate_report import only_on, passes, propose, render_report, write_outputs
from zotwise.checks.command import check_main
from zotwise.checks.pages import read_text
from zotwise.ingest import state as st

from checks_fakes import text_pdf, two_column_pdf

PAPERS = {
    "PAPA0001": ("Binding capacity of protein A resins", "The dynamic binding capacity was 41.5 mg/mL at 4 min."),
    "PAPB0002": ("Viral clearance by anion exchange", "Log reduction values above 5.2 were seen for MVM."),
    "PAPC0003": ("Ultrafiltration of monoclonal antibodies", "Flux fell to 22 LMH after 3 diavolumes."),
    "TEST0029": ("A paper with the wrong PDF attached", "Something unrelated entirely, 7 items."),
}
# The known-bad list config.toml would name: four wrong PDFs and a shared-PDF pair; only TEST0029 has a file here.
KNOWN_BAD = ("TEST0008", "TEST0029", "TEST0043", "TEST0015", "TEST0012", "TEST0025")


def _fixture(tmp_path, old_schema=False):
    data = tmp_path / "data"
    storage = tmp_path / "Zotero" / "storage"
    items = []
    for key, (title, body) in PAPERS.items():
        folder = storage / f"A{key[:7]}"
        folder.mkdir(parents=True)
        pdf = text_pdf([f"Journal\n{title}\nAuthors", "Intro " * 10, body])
        if key == "TEST0029":
            pdf = text_pdf(["Journal\nSomething else entirely about membranes\nAuthors", "x " * 30, body])
        (folder / "paper.pdf").write_bytes(pdf)
        items.append({"item_key": key, "title": title, "attachments": [
            {"attachment_key": folder.name, "is_pdf": True, "link_mode": "imported_file",
             "path": str(folder / "paper.pdf"), "exists": True, "sha256": hashlib.sha256(pdf).hexdigest()}]})
    (data / "zotero").mkdir(parents=True)
    (data / "zotero" / "inventory.json").write_text(json.dumps(
        {"items": items, "collections": [], "zotero_data_dir": str(tmp_path / "Zotero")}))
    corpus = sqlite3.connect(data / "corpus.sqlite")
    corpus.executescript("CREATE TABLE papers (item_key TEXT, title TEXT); "
                         "CREATE TABLE results (item_key TEXT, position INTEGER, claim TEXT, value TEXT, units TEXT, "
                         "conditions TEXT, evidence_location TEXT, evidence_quote TEXT); "
                         "CREATE TABLE related (item_key TEXT, neighbour_key TEXT, rank INTEGER);")
    for key, (title, body) in PAPERS.items():
        corpus.execute("INSERT INTO papers VALUES (?, ?)", (key, title))
        corpus.execute("INSERT INTO results VALUES (?, 1, 'c', 'v', 'u', '', 'Results; PDF p. 3', ?)",
                       (key, body.rstrip(".")))
    corpus.executemany("INSERT INTO related VALUES (?, ?, 1)", [("PAPA0001", "PAPB0002"), ("PAPB0002", "PAPA0001")])
    corpus.commit()
    corpus.close()
    if old_schema:
        # A state database from before version 2: no sha256_read, no attachment_holds.
        state = sqlite3.connect(data / "state.sqlite")
        state.executescript("CREATE TABLE items (item_key TEXT, attachment_key TEXT, in_zotero INTEGER); "
                            "CREATE TABLE extractions (id INTEGER PRIMARY KEY, item_key TEXT, outcome TEXT, "
                            "sha256_zotero TEXT);")
    else:
        state = st.connect(data / "state.sqlite")
    for item in items:
        state.execute("INSERT INTO items (item_key, attachment_key, in_zotero) VALUES (?, ?, 1)",
                      (item["item_key"], item["attachments"][0]["attachment_key"]))
        state.execute("INSERT INTO extractions (item_key, outcome, sha256_zotero) VALUES (?, 'ok', ?)",
                      (item["item_key"], item["attachments"][0]["sha256"]))
    state.commit()
    state.close()
    return data


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("old_schema", [False, True])
def test_every_set_is_produced_and_both_databases_are_unchanged(tmp_path, old_schema):
    data = _fixture(tmp_path, old_schema)
    before = {name: _digest(data / name) for name in ("corpus.sqlite", "state.sqlite")}
    cal = run_calibration(data, seed=1, known_bad=KNOWN_BAD)
    sets = {c.set for c in cal.cases}
    assert sets == {"quote_own", "quote_related", "quote_random", "quote_altered", "title_own", "title_related",
                    "title_random", "title_known_bad"}
    own = [c for c in cal.cases if c.set == "quote_own"]
    assert all(c.score == 100.0 and c.numbers_ok for c in own)
    assert all(not c.numbers_ok for c in cal.cases if c.set == "quote_altered")
    # Known-bad keys absent from the library are skipped with a line each.
    assert sum("known-bad" in s for s in cal.skipped) == len(KNOWN_BAD) - 1
    assert {name: _digest(data / name) for name in before} == before


def test_a_known_bad_file_gone_from_storage_is_skipped(tmp_path):
    data = _fixture(tmp_path)
    (tmp_path / "Zotero" / "storage" / "ATEST002" / "paper.pdf").write_bytes(text_pdf(["A new right file"]))
    cal = run_calibration(data, seed=1, known_bad=KNOWN_BAD)
    assert not [c for c in cal.cases if c.set == "title_known_bad"]
    assert any(s.startswith("known-bad TEST0029") for s in cal.skipped)


def test_a_write_to_either_database_raises(tmp_path):
    data = _fixture(tmp_path)
    for name in ("corpus.sqlite", "state.sqlite"):
        conn = open_ro(data / name)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE x (y)")
        conn.close()


def test_calibration_opens_nothing_writable(tmp_path, monkeypatch):
    data = _fixture(tmp_path)
    seen = []
    real = sqlite3.connect

    def spy(target, *a, **kw):
        seen.append(str(target))
        return real(target, *a, **kw)
    monkeypatch.setattr(cal_mod.sqlite3, "connect", spy)
    run_calibration(data, seed=1)
    assert seen and all(t.startswith("file:") and t.endswith("?mode=ro") for t in seen)


def test_the_proposal_is_the_lowest_value_at_which_no_wrong_pair_passes():
    wrong = [Case("quote_random", "K", "results", "1", 71.3, True), Case("quote_random", "K", "results", "2", 88.0, False),
             Case("quote_related", "K", "results", "3", 64.0, True)]
    assert propose(wrong) == 71.5
    assert not passes(wrong[1], 50)          # numbers absent: never passes
    assert propose([Case("title_random", "K", "title", "X", 100.0, None)]) is None
    assert propose([]) == 0.0


def test_altering_changes_one_digit_or_moves_a_decimal_point():
    rng = random.Random(3)
    seen = {alter("capacity 41.5 mg/mL at 4 min", rng) for _ in range(40)}
    assert "capacity 4.15 mg/mL at 4 min" in seen
    assert all(s != "capacity 41.5 mg/mL at 4 min" for s in seen)
    assert alter("no digits here", rng) is None


def test_the_report_and_tsv_are_the_only_files_written(tmp_path):
    data = _fixture(tmp_path)
    files_before = {p for p in data.rglob("*")}
    cal = run_calibration(data, seed=1)
    md, tsv = write_outputs(cal, data / "checks")
    assert {p for p in data.rglob("*")} - files_before == {data / "checks", md, tsv}
    text = md.read_text()
    assert "## Proposed thresholds" in text and "Seed: 1." in text and "quote_altered" in text
    assert "## Page stats for the unreadable rule" in text and "\u2014" not in text
    rows = tsv.read_text().splitlines()
    assert rows[0].split("\t") == ["set", "item_key", "field", "position_or_page", "score", "numbers_ok",
                                   "page_length", "page_bad_share", "quote_numbers", "missing_numbers", "span",
                                   "title_words", "doi_found"]
    assert len(rows) == len(cal.cases) + 1
    assert ALTERED == 500


def test_the_command_writes_only_its_report_and_prints_the_paths(tmp_path, monkeypatch):
    data = _fixture(tmp_path)
    from zotwise.config import Config
    cfg = Config(vault_root=tmp_path / "vault", data_dir=data)
    monkeypatch.setattr("zotwise.checks.command.load_config", lambda: cfg)
    out = io.StringIO()
    assert check_main(["calibrate", "--sample", "3"], out) == 0
    assert "Calibration: 3 papers" in out.getvalue() and (data / "checks" / "calibration.md").exists()
    # It reads the stores and writes only the report: no lock and no run log.
    assert not (data / "library.lock").exists() and not (data / "logs").exists()


def test_render_report_lists_the_nearest_below():
    cases = [Case("quote_own", f"K{i}", "results", "1", 60.0 + i, True, 900, 0.0, f"quote {i}", "PDF p. 1")
             for i in range(50)]
    cases += [Case("quote_random", "R", "results", "1", 80.0, True)]
    text = render_report(cal_mod.Calibration(seed=5, papers=50, cases=cases))
    assert "`check_quote_threshold`: 80.5" in text
    nearest = text.split("nearest below the proposal")[1].split("##")[0]
    assert nearest.count("- [ ] ") == 21 and "K20 results 1: score 80.0" in nearest


def test_short_titles_are_scored_but_kept_out_of_the_title_rates():
    def title(set_name, key, score, words, doi=False):
        return Case(set_name, key, "title", "X", score, None, 900, 0.0, "t", title_words=words, doi_found=doi)
    cases = [title("title_own", "A", 100.0, 6), title("title_own", "B", 100.0, 2),
             # A short title scoring 100 on another paper's pages would block every proposal if it counted.
             title("title_random", "B", 100.0, 1), title("title_random", "A", 40.0, 6),
             # A short title whose DOI is found is decided by the DOI, not left out.
             title("title_related", "C", 30.0, 2, doi=True)]
    assert cases[1].title_too_short and not cases[4].title_too_short
    text = render_report(cal_mod.Calibration(seed=5, papers=3, cases=cases))
    assert "`title_too_short` (under 4 words, no DOI found): 2 cases, 1 of them on their own PDF" in text
    assert "`check_title_threshold`: none" in text      # the DOI pair passes at any threshold
    rates = text.split("Titles (pass:")[1].split("## Proposed")[0]
    assert "| 95 | 50.0% (1) | 0.0% (0) |" in rates       # 2 wrong pairs counted, 1 real title


def _planted(tmp_path):
    """The fixture with one real quote whose number differs from its page's: 41.6 where the page says 41.5."""
    data = _fixture(tmp_path)
    corpus = sqlite3.connect(data / "corpus.sqlite")
    corpus.execute("INSERT INTO results VALUES ('PAPA0001', 2, 'c', 'v', 'u', '', 'Results; PDF p. 3', "
                   "'The dynamic binding capacity was 41.6 mg/mL at 4 min')")
    corpus.commit()
    corpus.close()
    return data


def test_every_new_column_is_filled_and_a_missing_number_is_listed(tmp_path):
    data = _planted(tmp_path)
    cal = run_calibration(data, seed=1)
    _, tsv = write_outputs(cal, data / "checks", min_chars=1)
    lines = tsv.read_text().splitlines()
    head = lines[0].split("\t")
    rows = [dict(zip(head, r.split("\t"))) for r in lines[1:]]
    quotes = [r for r in rows if r["field"] == "results"]
    titles = [r for r in rows if r["field"] == "title"]
    assert quotes and titles
    assert all(r["quote_numbers"] and r["span"] and r["title_words"] == "" for r in quotes)
    assert all(r["title_words"].isdigit() and r["doi_found"] in ("0", "1") and r["span"] for r in titles)
    planted = [r for r in quotes if r["set"] == "quote_own" and r["position_or_page"] == "2"]
    assert planted[0]["quote_numbers"] == "41.6 4" and planted[0]["missing_numbers"] == "41.6"
    assert "41.5 mg/ml" in planted[0]["span"] and "\t" not in planted[0]["span"]
    text = (data / "checks" / "calibration.md").read_text()
    missing = text.split("## Missing numbers")[1].split("\n## ")[0]
    assert "| `N.N` | `N.N` | 1 | `41.6` / `41.5` (PAPA0001 2) |" in missing


def test_pages_under_the_cut_offs_are_left_out_of_the_rates(tmp_path):
    data = _planted(tmp_path)
    cal = run_calibration(data, seed=1)
    # Every fixture page is under 200 characters: nothing is rated at the default cut-offs.
    default = render_report(cal)
    assert "`--min-chars 200`, `--max-bad-share 0.05`" in default
    assert "| 95 | n/a | n/a |" in default.split("Quotes (pass")[1]
    assert "Missing numbers (0 of 0 real quotes" in default
    readable = render_report(cal, min_chars=1, max_bad_share=0.5)
    assert "`--min-chars 1`, `--max-bad-share 0.5`" in readable and "left out of the rates" in readable
    assert "| 95 | n/a | n/a |" not in readable.split("Quotes (pass")[1]
    assert "Missing numbers (1 of 5 real quotes" in readable


def test_a_case_is_unreadable_only_when_every_judged_page_is():
    case = Case("title_own", "K", "title", "K", 90.0, None, 300, 0.0, page_stats=((10, 0.0), (300, 0.0)))
    assert not case.unreadable(200, 0.05) and case.unreadable(400, 0.05)
    assert Case("quote_own", "K", "results", "1", 90.0, True, 150, 0.0).unreadable(200, 0.05)
    assert not Case("quote_random", "K", "results", "1", 90.0, True).unreadable(200, 0.05)


def test_wrong_pairs_that_pass_are_listed_with_both_titles():
    cases = [Case("quote_random", "A", "results", str(i), 100.0, True, 900, 0.0, owner="B") for i in range(3)]
    cases += [Case("title_random", "A", "title", "B", 100.0, None, 900, 0.0, owner="B", title_words=6,
                   doi_found=False),
              Case("quote_related", "C", "results", "1", 60.0, True, 900, 0.0, owner="A")]
    cal = cal_mod.Calibration(seed=5, papers=3, cases=cases, titles={"A": "Paper A title", "B": "Paper B title"})
    text = render_report(cal).split("## Wrong pairs that pass")[1].split("\n## ")[0]
    assert "(1 pairs)" in text and "Quotes at 95, titles at 95" in text
    assert '- [ ] A "Paper A title" on B "Paper B title": 3 quotes, title passes, top score 100.0' in text
    assert "C " not in text


def test_a_quote_passing_only_on_the_column_reading_is_counted(tmp_path):
    left = ["Ion exchange resins were first made", "in the nineteen thirties from phenol",
            "and formaldehyde by Adams and Holmes,", "who saw the exchange of calcium ions"]
    right = ["The suppressed conductivity detector", "removed the eluent background and so",
             "made ion chromatography practical,", "though the peak efficiency was only"]
    pdf = read_text(two_column_pdf(left, right))
    row = {"item_key": "K", "position": 1, "evidence_location": "PDF p. 1"}
    case = cal_mod._score_on("quote_own", row, "in the nineteen thirties from phenol and formaldehyde by Adams",
                             pdf, "K")
    assert case is not None and case.without_columns is not None and case.without_symbols is None
    assert (case.without_columns[0] or 0) < 80 <= (case.score or 0)
    assert only_on(case, 80) == ["columns"]


def test_the_report_gives_the_new_reading_shares_and_lists_wrong_pairs_they_let_through():
    real = [Case("quote_own", f"K{i}", "results", "1", 96.0, True, 900, 0.0, "q", "PDF p. 1") for i in range(4)]
    real[0] = dataclasses.replace(real[0], without_columns=(60.0, True))
    real[1] = dataclasses.replace(real[1], without_symbols=(90.0, False))
    wrong = [Case("quote_random", "A", "results", "2", 97.0, True, 900, 0.0, "a wrong quote", owner="B",
                  without_symbols=(70.0, True)),
             Case("quote_random", "C", "results", "3", 50.0, True, 900, 0.0, "q", owner="D")]
    cal = cal_mod.Calibration(seed=5, papers=4, cases=real + wrong, titles={})
    report = render_report(cal)
    section = report.split("## New readings")[1].split("\n## ")[0]
    assert "| 80 | 25.0% (1) | 25.0% (1) |" in section
    pairs = report.split("## Wrong pairs that pass")[1].split("\n## ")[0]
    assert "pass at 80 only because of a new reading: 1." in pairs
    assert '- [ ] A row 2 on B: score 97.0, only on the symbol reading; "a wrong quote"' in pairs


def test_four_workers_give_the_same_cases_as_one(tmp_path):
    # The PDFs are read ahead on processes; the cases and skipped lines are the same, in order.
    data = _fixture(tmp_path, False)
    one, four = run_calibration(data, seed=1, workers=1), run_calibration(data, seed=1, workers=4)
    assert one.cases == four.cases and len(one.cases) > 0
    assert one.skipped == four.skipped and one.papers == four.papers


def test_with_no_known_bad_list_the_set_is_empty(tmp_path):
    """The list is library data in config.toml; a new install has none, and calibration still runs."""
    cal = run_calibration(_fixture(tmp_path), seed=1)
    assert not [c for c in cal.cases if c.set == "title_known_bad"]
    assert not [s for s in cal.skipped if "known-bad" in s]
