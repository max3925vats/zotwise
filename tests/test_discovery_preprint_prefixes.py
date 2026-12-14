"""One list of preprint DOI prefixes, read by every place that decides from a DOI whether a paper is a preprint.

bioRxiv and medRxiv register DOIs from 2025-11-30 under 10.64898 (older ones stay under 10.1101), so a list that
only knows 10.1101 calls every new bioRxiv paper a journal article. Each list used to be typed out separately, and
they drifted; these tests pin the new prefix everywhere and keep the lists from being typed out again.
"""

import pytest

from zotwise.discovery import published, records
from zotwise.discovery.feeds import preprint as preprint_feed
from zotwise.discovery.records import from_semanticscholar
from zotwise.discovery.worktypes import PREPRINT_DOI_PREFIXES, RXIV_DOI_PREFIXES, findpapers_type

from s2_fakes import s2_paper

NEW_RXIV = "10.64898/2026.01.05.700001"
OLD_RXIV = "10.1101/2025.11.20.600001"


def test_shared_list_knows_both_rxiv_prefixes():
    assert {"10.1101/", "10.64898/"} <= set(RXIV_DOI_PREFIXES) <= set(PREPRINT_DOI_PREFIXES)


@pytest.mark.parametrize("doi", [OLD_RXIV, NEW_RXIV])
def test_semantic_scholar_record_is_preprint(doi):
    assert from_semanticscholar(s2_paper("R1", doi=doi)).is_preprint is True


@pytest.mark.parametrize("doi", [OLD_RXIV, NEW_RXIV])
def test_findpapers_type_is_preprint(doi):
    assert findpapers_type("article", {"semanticscholar"}, doi) == ("preprint", True)


def test_journal_doi_still_not_preprint():
    assert from_semanticscholar(s2_paper("R1", doi="10.1016/j.chroma.2026.1")).is_preprint is False
    assert findpapers_type("article", {"semanticscholar"}, "10.1016/j.chroma.2026.1") == ("article", False)


def test_modules_read_the_shared_list():
    # The record builders and the published-version finder take the list itself (or extend it), so a prefix added
    # once reaches all of them.
    assert not hasattr(records, "S2_PREPRINT_PREFIXES")
    assert published.RXIV_PREFIXES is RXIV_DOI_PREFIXES
    assert published.PREPRINT_PREFIXES[:len(PREPRINT_DOI_PREFIXES)] == PREPRINT_DOI_PREFIXES
    assert len(set(published.PREPRINT_PREFIXES)) == len(published.PREPRINT_PREFIXES)


def test_preprint_feed_prefixes_are_in_the_shared_list():
    # The feed asks Crossref per server, so it keeps its own (prefix, server) pairs; every prefix it asks must still
    # be one the classifiers call a preprint.
    assert {f"{p}/" for p, _server in preprint_feed.PREFIXES} <= set(PREPRINT_DOI_PREFIXES)
