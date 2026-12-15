"""The merges files keep what is already written when entries are added or removed."""

from pathlib import Path

from zotwise.consolidate.store import append_entries, read_entries, remove_entries

HAND = "# My own notes on these decisions\n- relate: [a, b]  # checked by hand\n  decided_by: owner\n"


def test_append_keeps_every_existing_byte(tmp_path: Path):
    path = tmp_path / "concepts_merges.yaml"
    path.write_text(HAND)
    append_entries(path, [{"broader": "c", "narrower": ["d"], "decided_by": "pass2-r", "confidence": "high"}])
    text = path.read_text()
    assert text.startswith(HAND) and [e.get("broader") for e in read_entries(path)] == [None, "c"]


def test_append_to_an_absent_or_empty_file_writes_it_fresh(tmp_path: Path):
    path = tmp_path / "merges_review.yaml"
    append_entries(path, [{"relate": ["a", "b"]}])
    path2 = tmp_path / "two.yaml"
    path2.write_text("[]\n")
    append_entries(path2, [{"relate": ["a", "b"]}])
    assert read_entries(path) == read_entries(path2) == [{"relate": ["a", "b"]}]


def test_append_to_a_flow_style_file_rewrites_it_whole_rather_than_break_it(tmp_path: Path):
    path = tmp_path / "concepts_merges.yaml"
    path.write_text("[{relate: [a, b], decided_by: owner}]\n")
    append_entries(path, [{"relate": ["c", "d"]}])
    assert read_entries(path) == [{"relate": ["a", "b"], "decided_by": "owner"}, {"relate": ["c", "d"]}]
    assert not (tmp_path / "concepts_merges.yaml.tmp").exists()


def test_remove_keeps_comments_and_the_other_entries(tmp_path: Path):
    path = tmp_path / "concepts_merges.yaml"
    path.write_text(HAND + "- relate: [c, d]\n  decided_by: pass2-r\n")
    remove_entries(path, [1])
    text = path.read_text()
    assert "# My own notes" in text and "# checked by hand" in text and "pass2-r" not in text
    remove_entries(path, [0])
    assert read_entries(path) == []


def test_hand_decisions_old_and_new_read_as_the_owner():
    """New hand decisions write `owner`; files from earlier versions name the owner by first name instead, and
    every reader takes both as the same. A run's own value stays as written."""
    from zotwise.consolidate.deciders import OWNER, decider
    from zotwise.consolidate.store import accepted
    assert accepted({"id": "r-1", "proposed_by": "pass2-r", "relate": ["a", "b"]})["decided_by"] == OWNER == "owner"
    assert decider("owner") == decider("alex") == "owner"
    assert decider("pass2-20261016T010203Z") == "pass2-20261016T010203Z"
    assert decider(None) is None and decider("") is None
