"""The store upkeep tasks and settings the app offers beside the corpus card: Tidy discovery store with its dry run,
Compact discovery store with a plain confirm that shows the sizes, and the two upkeep keys in the app's Discovery
settings group."""

import re
from pathlib import Path

from zotwise.control.actions import find

from app_render import render, text_of
from test_app_rendered import _review

APP = Path(__file__).resolve().parents[1] / "app" / "zotwise.html"


def test_tidy_is_a_write_under_both_locks_with_a_read_only_dry_run_twin() -> None:
    tidy, dry = find("discovery.tidy"), find("discovery.tidy.dry_run")
    assert tidy.kind == "write" and tidy.locks == "both" and tidy.words == ("discovery", "tidy")
    assert not tidy.network and tidy.model_task is None and tidy.paid == ""
    assert dry.kind == "read" and dry.fixed == ("--dry-run",) and dry.locks == "none" and dry.dry
    # A chat may dry-run it: it writes nothing and reaches nothing.
    assert dry.chat and not tidy.chat


def test_compact_is_a_plain_write_not_a_red_one() -> None:
    compact = find("discovery.compact")
    assert compact.kind == "write" and compact.locks == "both" and compact.words == ("discovery", "compact")
    # It loses nothing: no strong warning, so the app's confirm is the plain one.
    assert compact.kind != "destructive" and compact.warning == "" and compact.paid == ""


def test_the_app_files_both_under_housekeeping_and_shows_the_two_keys_in_discovery_settings() -> None:
    script = APP.read_text(encoding="utf-8")
    assert 'if (["discovery.tidy", "discovery.compact"].includes(a.name)) return "housekeeping";' in script
    keys = re.search(r"const DISCOVERY_KEYS = \[([^\]]*)\]", script)
    assert keys is not None
    assert '"discovery_slim_after_days"' in keys.group(1) and '"alerts_raw_keep_days"' in keys.group(1)


def test_the_compact_confirm_shows_the_store_size_and_what_it_gives_back() -> None:
    got = _review("discovery.compact", "compact", {})
    dialog = got["dialog"]
    assert "This will run:" in dialog and "I understand" not in dialog
    assert "The discovery store is 412.6 MB, 236.4 MB of it free inside" in dialog
    assert "It loses nothing." in dialog
    assert any("discovery.compact" in c for c in got["starts"])


def test_the_tidy_card_runs_its_dry_run_from_the_same_card() -> None:
    dom = render(steps="""
  document.querySelector('[data-tab="control"]').click();
  await wait(300);
  [...document.querySelectorAll('.tile')].find((t) => t.textContent.includes('housekeeping')).click();
  await wait(300);
""")
    shown = text_of(dom, "view-control")
    assert "Tidy the discovery store" in shown and "Give the space freed inside the discovery store back" in shown
    # The dry run folds into the tidy's own card rather than being a task of its own.
    assert "What a tidy of the discovery store would remove" not in shown
