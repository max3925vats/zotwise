"""`zotwise check`: the count of hubs the ask server cannot read."""

from ask_fakes import build
from zotwise.checks.hubs import hub_line, unreadable_hubs


def test_a_missing_hub_is_counted_and_named(tmp_path):
    cfg = build(tmp_path)    # Capto MMC's hub is there; solvation's is not
    assert unreadable_hubs(cfg) == (1, ["solvation"])
    assert hub_line(cfg) == "Hubs ask cannot read: 1: solvation"


def test_a_folder_in_place_of_a_hub_is_unreadable_and_all_readable_is_zero(tmp_path):
    cfg = build(tmp_path)
    hub = cfg.vault_root / "Literature/Connections/Concepts/solvation.md"
    hub.write_text("# solvation\n")
    assert hub_line(cfg) == "Hubs ask cannot read: 0"
    hub.unlink()
    hub.mkdir()
    assert unreadable_hubs(cfg) == (1, ["solvation"])


def test_no_corpus_database_says_not_known(tmp_path):
    cfg = build(tmp_path)
    cfg.corpus_db_path.unlink()
    assert hub_line(cfg).startswith("Hubs ask cannot read: not known")
