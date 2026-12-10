"""The discovery list files: loaders validate, skip and count."""

from pathlib import Path

import pytest

from zotwise.discovery.lists import ListError, load_authors, load_journals, load_lists, load_queries

WATCHLIST = '''
[[journal]]
name = "Journal of Chromatography A"
issn = ["0021-9673", "1873-3778"]
section = "close"
enabled = true

[[journal]]
name = "The Journal of Physical Chemistry A"
issn = ["1089-5639", "1520-5215"]
section = "adjacent"
enabled = false
note = "off until confirmed"

[[journal]]
name = "Annual Review of Biophysics"
issn = "1936-122X"
section = "adjacent"
'''
AUTHORS = '''
[[author]]
name = "Gianna Varetto"
openalex_ids = ["A5000000401"]
confirmed_by = "Sam"
confirmed_on = "2026-11-21"

[[author]]
name = "Stellan M. Orwick"
openalex_ids = ["A5000000402", "A5000000403"]
confirmed_by = "Sam"
confirmed_on = "2026-11-21"
note = "two profiles"

[[author]]
name = "Someone Proposed"
openalex_ids = ["A1"]
confirmed_by = ""
'''
QUERIES = '''
[[query]]
name = "multimodal chromatography"
section = "close"
europepmc = "(\\"multimodal chromatography\\" OR \\"mixed-mode chromatography\\")"
'''


def _write(folder: Path, watchlist: str = WATCHLIST, authors: str = AUTHORS, queries: str = QUERIES) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "watchlist.toml").write_text(watchlist, encoding="utf-8")
    (folder / "authors.toml").write_text(authors, encoding="utf-8")
    (folder / "queries.toml").write_text(queries, encoding="utf-8")
    return folder


def test_good_files_load_and_count_what_is_left_out(tmp_path):
    lists = load_lists(_write(tmp_path))
    assert [j.name for j in lists.journals] == ["Journal of Chromatography A", "Annual Review of Biophysics"]
    assert lists.journals[0].issns == ("0021-9673", "1873-3778")
    assert lists.journals[1].issns == ("1936-122X",)          # a single ISSN as a string, X check digit
    assert [a.name for a in lists.authors] == ["Gianna Varetto", "Stellan M. Orwick"]
    assert lists.authors[1].openalex_ids == ("A5000000402", "A5000000403")
    assert lists.queries[0].europepmc.startswith('("multimodal chromatography"')
    assert (lists.journals_off, lists.authors_unconfirmed) == (1, 1)
    assert lists.skipped_line() == "1 journal off, 1 author unconfirmed"


def test_disabled_journal_is_loaded_but_not_fed(tmp_path):
    journals = load_journals(_write(tmp_path) / "watchlist.toml")
    assert [j.enabled for j in journals] == [True, False, True]
    assert journals[1].note == "off until confirmed"


def test_unconfirmed_author_is_skipped(tmp_path):
    authors = load_authors(_write(tmp_path) / "authors.toml")
    assert [a.confirmed for a in authors] == [True, True, False]


@pytest.mark.parametrize("file, text, expected", [
    ("watchlist.toml", WATCHLIST.replace('enabled = true', 'enabld = true'),
     "watchlist.toml: [[journal]] 1 (Journal of Chromatography A): unknown key 'enabld'"),
    ("authors.toml", AUTHORS.replace('note = "two profiles"', 'orcid = "x"'),
     "authors.toml: [[author]] 2 (Stellan M. Orwick): unknown key 'orcid'"),
    ("queries.toml", QUERIES + 'pubmed = "x"\n', "queries.toml: [[query]] 1 (multimodal chromatography): unknown key 'pubmed'"),
    ("queries.toml", "[[querys]]\nname = 'x'\n", "queries.toml: unknown key 'querys'"),
])
def test_unknown_key_names_file_and_key(tmp_path, file, text, expected):
    folder = _write(tmp_path)
    (folder / file).write_text(text, encoding="utf-8")
    with pytest.raises(ListError) as exc:
        load_lists(folder)
    assert expected in str(exc.value)


@pytest.mark.parametrize("issn", ["00219673", "0021-967", "0021-967x", "ABCD-1234"])
def test_bad_issn(tmp_path, issn):
    folder = _write(tmp_path, watchlist=WATCHLIST.replace("1873-3778", issn))
    with pytest.raises(ListError, match=f"ISSN '{issn}' is not of the form 1234-567X"):
        load_journals(folder / "watchlist.toml")


def test_bad_section_and_missing_key(tmp_path):
    folder = _write(tmp_path, queries=QUERIES.replace('"close"', '"near"'))
    with pytest.raises(ListError, match="section must be 'close' or 'adjacent', not 'near'"):
        load_queries(folder / "queries.toml")
    folder = _write(tmp_path, queries=QUERIES.replace('section = "close"\n', ""))
    with pytest.raises(ListError, match="missing key 'section'"):
        load_queries(folder / "queries.toml")


def test_missing_file_is_an_error(tmp_path):
    folder = _write(tmp_path)
    (folder / "authors.toml").unlink()
    with pytest.raises(ListError, match="authors.toml: not found"):
        load_lists(folder)


# The optional findpapers string

def test_a_query_without_findpapers_has_none(tmp_path):
    assert load_lists(_write(tmp_path)).queries[0].findpapers is None


def test_a_query_with_findpapers_keeps_it(tmp_path):
    text = QUERIES + 'findpapers = "[multimodal chromatography] OR [mixed-mode chromatography]"\n'
    q = load_lists(_write(tmp_path, queries=text)).queries[0]
    assert q.findpapers == "[multimodal chromatography] OR [mixed-mode chromatography]"
    assert q.europepmc.startswith('("multimodal chromatography"')


@pytest.mark.parametrize("value", ['""', '"   "', "3"])
def test_an_empty_or_non_string_findpapers_is_an_error_naming_the_file(tmp_path, value):
    with pytest.raises(ListError) as err:
        load_lists(_write(tmp_path, queries=QUERIES + f"findpapers = {value}\n"))
    assert str(err.value).endswith(
        "queries.toml: [[query]] 1 (multimodal chromatography): findpapers must be a non-empty string")
