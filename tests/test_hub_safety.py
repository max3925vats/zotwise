"""Hand-written text in concept hubs survives identity changes and orphaning.

Each test reproduces one finding of a code audit (H1 to H10, TF-10).
"""

import json
import logging
from pathlib import Path

from zotwise.render.hubs import name_taken, pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a
from zotwise.render.paths import HUB_DIR

from conftest import FLAT

NOTES = "## Notes\nMy synthesis, hand written.\n"


def _rec(*topics: str) -> dict:
    return {"bib": {"authors": ["A Author"], "year": 2001}, "study_type": "experimental",
            "core_finding": "Found.", "concepts": {"topics": list(topics)}}


class Hubs:
    def __init__(self, root: Path) -> None:
        self.corpus, self.index, self.vault = root / "corpus", root / "index", root / "vault"
        self.corpus.mkdir()
        self.vault.mkdir()
        self.dir = self.vault / HUB_DIR

    def run(self, records: dict, **kw):
        for path in self.corpus.glob("*.json"):
            path.unlink()
        for key, record in records.items():
            (self.corpus / f"{key}.json").write_text(json.dumps(record))
        pass_a(self.corpus, self.index)
        entries = _load_yaml(self.index / INDEX_NAME)
        kw.setdefault("layout", FLAT)
        return pass_c(self.corpus, self.vault, entries, load_notenames(self.index), **kw)

    def hub(self, name: str) -> Path:
        return self.dir / f"{name}.md"

    def write_notes(self, name: str) -> str:
        text = self.hub(name).read_text().replace("## Notes\n", NOTES)
        self.hub(name).write_text(text)
        return text


def _persist(text: str) -> str:
    return text[text.index("<!-- PERSIST:BEGIN -->"):]


# H1: a plural-only entry gaining its singular, or the reverse, renames the hub in place.

def test_plural_entry_gaining_its_singular_renames_the_hub(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run({"P1": _rec("electrostatic interactions")})
    text = hubs.write_notes("electrostatic interactions")
    report = hubs.run({"P1": _rec("electrostatic interactions"), "P2": _rec("electrostatic interaction")})
    assert report.parked == [] and report.deleted == []
    assert report.renamed == ["electrostatic interactions.md -> electrostatic interaction.md"]
    assert _persist(hubs.hub("electrostatic interaction").read_text()) == _persist(text)
    # The reverse: the only singular paper leaves, and the hub follows the plural back.
    report = hubs.run({"P1": _rec("electrostatic interactions")})
    assert report.parked == [] and report.deleted == []
    assert _persist(hubs.hub("electrostatic interactions").read_text()) == _persist(text)
    assert [p.name for p in hubs.dir.glob("*.md")] == ["electrostatic interactions.md"]


# H2: a hand-made file at a live hub filename fails the run.

def test_hand_made_file_at_a_live_hub_name_fails_the_run(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.dir.mkdir(parents=True)
    hubs.hub("water").write_text("---\nmine: 1\n---\nno hub block\n")
    report = hubs.run({"P1": _rec("water")})
    assert report.failed == ["water"] and report.foreign == []
    assert hubs.hub("water").read_text() == "---\nmine: 1\n---\nno hub block\n"


# H3, TF-10: an orphan is untouched only when its frontmatter text is a fresh hub's.

def _orphan(tmp_path: Path, edit) -> tuple:
    hubs = Hubs(tmp_path)
    hubs.run({"P1": _rec("water", "ice")})
    hubs.hub("ice").write_text(edit(hubs.hub("ice").read_text()))
    edited = hubs.hub("ice").read_text()
    return hubs.run({"P1": _rec("water")}), hubs, edited


def test_frontmatter_comment_makes_an_orphan_touched(tmp_path):
    report, hubs, edited = _orphan(tmp_path, lambda t: t.replace("papers: 1\n", "papers: 1  # check K48 vs K63\n"))
    assert report.deleted == [] and report.parked == ["ice.md"]
    assert (hubs.dir / "_orphaned" / "ice.md").read_text() == edited


def test_user_tag_makes_an_orphan_touched(tmp_path):
    report, _, _ = _orphan(tmp_path, lambda t: t.replace("  - paper-concept/topics\n",
                                                          "  - paper-concept/topics\n  - reading\n"))
    assert report.deleted == [] and report.parked == ["ice.md"]


def test_unknown_key_makes_an_orphan_touched(tmp_path):
    report, _, _ = _orphan(tmp_path, lambda t: t.replace("type: paper-concept\n", "type: paper-concept\nrating: 5\n"))
    assert report.deleted == [] and report.parked == ["ice.md"]


def test_untouched_orphan_is_still_deleted(tmp_path):
    report, hubs, _ = _orphan(tmp_path, lambda t: t)
    assert report.deleted == ["ice.md"] and not hubs.hub("ice").exists()


# H4: marker lines as paper notes define them, in hubs too.

def test_machine_text_in_hub_notes_is_ordinary_and_markers_ignore_whitespace(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run({"P1": _rec("water")})
    text = hubs.hub("water").read_text().replace("## Notes\n", "## Notes\nMACHINE: and <!-- MACHINE: x -->\n")
    text = text.replace("<!-- MACHINE:BEGIN id=hub -->\n", "  <!-- MACHINE:BEGIN id=hub -->\n")
    hubs.hub("water").write_text(text)
    report = hubs.run({"P1": dict(_rec("water"), core_finding="Changed.")})
    assert report.failed == [] and report.foreign == [] and report.written == ["water"]
    assert "MACHINE: and <!-- MACHINE: x -->" in hubs.hub("water").read_text()


# H8: --dry-run reports the same failures as the real run.

def _name_held_by_orphan(tmp_path: Path, blocked: bool) -> Hubs:
    hubs = Hubs(tmp_path)
    hubs.run({"P1": _rec("water")})
    text = hubs.hub("water").read_text().replace("concept_key: water\n", "concept_key: zzz\n")
    hubs.hub("water").write_text(text.replace("## Notes\n", NOTES))
    if blocked:
        (hubs.dir / "_orphaned").mkdir()
        (hubs.dir / "_orphaned" / "water.md").write_text("parked before\n")
    return hubs


def test_dry_run_reports_a_write_the_real_run_refuses(tmp_path):
    hubs = _name_held_by_orphan(tmp_path, blocked=True)
    dry = hubs.run({"P1": _rec("water")}, dry_run=True)
    real = hubs.run({"P1": _rec("water")})
    assert real.failed == ["water"] and dry.failed == real.failed and "water" not in dry.written


def test_dry_run_counts_a_name_freed_by_parking(tmp_path):
    hubs = _name_held_by_orphan(tmp_path, blocked=False)
    dry = hubs.run({"P1": _rec("water")}, dry_run=True)
    assert dry.failed == [] and dry.parked == ["water.md"] and dry.written == ["water"]


# H9: the parked hub's log never names its own canonical as "now an alias of".

def test_orphan_log_does_not_name_its_own_canonical(tmp_path, caplog):
    hubs = _name_held_by_orphan(tmp_path, blocked=False)
    with caplog.at_level(logging.WARNING):
        report = hubs.run({"P1": _rec("water")})
    assert report.parked == ["water.md"] and "hub-orphaned water.md" in caplog.text
    assert "now an alias of" not in caplog.text


# H10: a case-only rename never lands on a different file (a case-sensitive volume holds both).

def test_case_only_rename_checks_every_name_not_casefold_alone():
    assert name_taken(["Foo.md", "foo.md"], "foo.md", "Foo.md")
    assert not name_taken(["Foo.md"], "foo.md", "Foo.md")
    assert name_taken(["Bar.md"], "bar.md", None)
    assert not name_taken(["Other.md"], "bar.md", None)
