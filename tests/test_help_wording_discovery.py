"""The discovery help and messages say what each command does: its network, its writes, its defaults and the
commands that read each shared option.

Help text is read the way a user sees it, from `--help`, with argparse's line wrapping folded away."""

import io
import json
import sqlite3
from typing import List, Tuple

import pytest

from zotwise.discovery import command
from zotwise.discovery.explore import fetch
from zotwise.discovery.store import open_store, store_path

from related_fakes import FakeFactory
from test_discovery_explore import COLLECTIONS, _cfg, _items, _setup
from test_explore_dry_runs import snapshot


def help_of(argv: List[str], capsys) -> str:
    with pytest.raises(SystemExit) as exc:
        command.discovery_main([*argv, "--help"])
    assert exc.value.code == 0
    return " ".join(capsys.readouterr().out.split())


def option_help(text: str, flag: str) -> str:
    """The help of one option, from its flag in the options list (not the usage line) to the next option."""
    text = text[text.index("options:"):]
    start = text.index(f" {flag}")
    rest = text[start + len(flag) + 1:]
    nxt = rest.find(" --")
    return rest if nxt < 0 else rest[:nxt]


def run(argv: List[str]) -> Tuple[int, str]:
    out = io.StringIO()
    code = command.discovery_main(argv, out, factory=FakeFactory())
    return code, out.getvalue()


# --- what a command reaches and writes ---------------------------------------------------------------------------

def test_run_help_says_ticked_papers_go_to_zotero_first_with_crossref(capsys):
    text = help_of(["run"], capsys)
    assert "adds the ticked papers to Zotero" in text
    assert "Crossref" in text


def test_run_dry_run_has_its_own_help_naming_the_live_probes(capsys):
    dry = option_help(help_of(["run"], capsys), "--dry-run")
    for service in ("Crossref", "OpenAlex", "Europe PMC", "Semantic Scholar", "IMAP", "Zotero"):
        assert service in dry, dry
    assert "writes nothing" in dry
    # The other commands keep the plain dry-run line.
    assert "Crossref" not in option_help(help_of(["note"], capsys), "--dry-run")


def test_add_ticked_help_names_explore_notes_and_opening_zotero(capsys):
    text = help_of(["add-ticked"], capsys)
    assert "weekly, explore, backlog and backfill notes" in text
    assert "opens Zotero" in text
    assert "add-ticked" in option_help(text, "--list")


def test_explore_help_says_migrate_uses_the_network(capsys):
    text = help_of(["explore"], capsys)
    assert "migrate (network" in text


def test_explore_estimate_help_says_it_asks_openalex_and_stores(capsys):
    est = option_help(help_of(["explore"], capsys), "--estimate")
    assert "OpenAlex" in est and "stores" in est, est
    assert "-n" in est and "writes nothing" in est, est


def test_cuts_without_a_store_points_at_collect_only(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, _items())
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": _items(), "collections": COLLECTIONS}),
                                                       encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    code, text = run(["cuts"])
    assert code == 1
    assert "discovery run --collect-only" in text and "--dry-run" not in text


# --- defaults and the commands that read each option -------------------------------------------------------------

@pytest.mark.parametrize("action, words", [
    (["triage"], "default triage_mode"),
    (["triage-trial"], "default subscription"),
    (["explore"], "default subscription"),
    (["backlog"], "required"),
    (["backfill"], "required"),
])
def test_route_help_names_each_commands_default(capsys, action, words):
    assert words in option_help(help_of(action, capsys), "--route")


@pytest.mark.parametrize("action, words", [
    (["explore"], "explore triage"),
    (["backlog"], "backlog match"),
    (["backlog"], "backlog triage"),
    (["backfill"], "backfill triage"),
    (["alerts"], "alerts match"),
    (["alerts"], "rematch"),
    (["preprints"], "preprints published"),
    (["triage"], "due candidates"),
])
def test_limit_help_names_its_users(capsys, action, words):
    assert words in option_help(help_of(action, capsys), "--limit")


def test_sample_help_on_alerts_is_review_sheets_number(capsys):
    sample = option_help(help_of(["alerts"], capsys), "--sample")
    assert "review-sheet" in sample and "listings" in sample, sample


def test_enrich_help_says_which_fields_use_the_network(capsys):
    text = help_of(["enrich"], capsys)
    refresh = option_help(text, "--refresh")
    assert "OpenAlex" in refresh and "titles (local)" in refresh, refresh
    assert "network" in text.split("options:")[0]


def test_backfill_feeds_help_names_only_its_own_five(capsys):
    from zotwise.discovery.backfill.harvest import FEEDS
    feeds = option_help(help_of(["backfill"], capsys), "--feeds")
    for f in FEEDS:
        assert f in feeds
    for weekly_only in ("scholar_alert", "s2_recs", "s2_similar"):
        assert weekly_only not in feeds, feeds


def test_trial_configs_help_names_the_real_default(capsys):
    from zotwise.discovery.triage.trial import DEFAULT_CONFIGS
    configs = option_help(help_of(["triage-trial"], capsys), "--configs")
    # argparse may wrap the list at a hyphen, so spaces are dropped before comparing.
    assert ",".join(DEFAULT_CONFIGS) in configs.replace(" ", ""), configs


# --- explore triage reports what it left out ---------------------------------------------------------------------

def test_explore_triage_prints_the_triage_report_lines(tmp_path, monkeypatch):
    """A stop (here the Batch API route with no `anthropic` package, as the real client factory raises it) still
    prints triage's own report lines, then the stop, and exits 1."""
    from zotwise.discovery.explore import command as explore_command
    from zotwise.discovery.explore import triage as explore_triage
    from test_explore_dry_runs import _similar
    # Outside the weekly run's window whatever the wall clock says: inside it triage would not start at all.
    monkeypatch.setattr(explore_triage, "weekly_window", lambda cfg, now: None)
    seen: List[str] = []
    monkeypatch.setattr(explore_command, "report_lines",
                        lambda *a, **k: seen.append("asked") or ["REPORT LINE FROM TRIAGE"])
    cfg, _ = _setup(tmp_path, monkeypatch, {"W900": 4, "W901": 5000, "W902": 2})
    monkeypatch.setattr(fetch, "similar_one", _similar)
    monkeypatch.setattr(fetch.LazyEngine, "get", lambda self: object())
    code, text = run(["explore", "--collection", "Multimodal", "--name", "MM"])
    assert code == 0, text
    from triage_fakes import write_hubs
    write_hubs(cfg)

    def no_package():
        from zotwise.discovery.triage.batch import ApiUnavailable
        raise ApiUnavailable("the `anthropic` package is not installed: run `uv add anthropic`")
    out = io.StringIO()
    code = command.discovery_main(["explore", "triage", "MM", "-r", "batch_api"], out, factory=FakeFactory(),
                                  client_factory=no_package)
    text = out.getvalue()
    assert code == 1, text
    assert seen and "REPORT LINE FROM TRIAGE" in text, text
    assert text.index("REPORT LINE FROM TRIAGE") < text.index("Triaged 0 this run"), text


# --- the estimate is a write; its -n twin is not ------------------------------------------------------------------

def _tables(cfg) -> List[str]:
    conn = sqlite3.connect(store_path(cfg.data_dir))
    try:
        return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    finally:
        conn.close()


def test_estimate_asks_openalex_and_stores_seed_ids_and_explore_tables(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {"W900": 40})
    open_store(store_path(cfg.data_dir)).close()
    assert not any(t.startswith("explore_") for t in _tables(cfg))
    code, text = run(["explore", "--collection", "Multimodal", "--estimate"])
    assert code == 0, text
    assert web.requests
    assert any(t.startswith("explore_") for t in _tables(cfg))
    conn = sqlite3.connect(store_path(cfg.data_dir))
    ids = conn.execute("SELECT COUNT(*) FROM library_topics WHERE openalex_id IS NOT NULL").fetchone()[0]
    conn.close()
    assert ids > 0
    assert "OpenAlex IDs" in text


def test_estimate_dry_run_sends_nothing_and_leaves_the_store_byte_identical(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {"W900": 40})
    open_store(store_path(cfg.data_dir)).close()
    before = snapshot(tmp_path)
    tables = _tables(cfg)
    code, text = run(["explore", "--collection", "Multimodal", "--estimate", "-n"])
    assert code == 0, text
    assert web.requests == []
    assert snapshot(tmp_path) == before
    assert _tables(cfg) == tables and not any(t.startswith("explore_") for t in tables)



def test_usd_total_help_names_the_trial_and_says_it_has_no_fallback(capsys):
    # The trial honours --usd-total on its Batch API arms; it has no fallback, so the help must not promise one.
    full = help_of(["triage-trial"], capsys)
    full = full[full.index("options:"):]
    # Its help names --usd-cap, so the slice runs to the next option of its own, not to the next " --".
    text = full[full.index(" --usd-total"):full.index(" --configs")]
    assert "triage-trial" in text, text
    trial = text[text.index("triage-trial"):]
    assert "Batch API route only" in trial and "has no fallback" in trial, text


def test_collect_only_help_says_its_papers_are_due_for_triage(capsys):
    # A collect-only run's sightings make papers due as a real run's do, so the hand flow triages them after.
    text = option_help(help_of(["run"], capsys), "--collect-only")
    assert "due for `discovery triage`" in text, text


def test_the_docs_say_to_move_a_paper_out_of_the_add_collection_and_why_a_copy_is_not_enough():
    # The page's advice rests on a rule the code keeps: a paper filed in a theme collection but left in the
    # Reference-covered add collection too is still a Reference paper, so it is not learned from; moved, it is.
    from pathlib import Path
    from zotwise.discovery.reference import REFERENCE, from_inventory, learning
    page = (Path(__file__).resolve().parents[1] / "docs" / "how-it-works" / "discovery.md").read_text(encoding="utf-8")
    flat = " ".join(page.split())
    assert "move the paper out of it into a collection of your own" in flat
    assert "Copying it is not enough: a paper in any Reference collection stays a Reference paper" in flat
    cols = [{"key": "PI", "name": "Pending Imports", "parent_key": None},
            {"key": "TH", "name": "Chromatography", "parent_key": None}]
    copied = {"item_key": "C", "title": "Copied", "collections": ["PI", "TH"]}
    moved = {"item_key": "M", "title": "Moved", "collections": ["TH"]}
    items = from_inventory(["Pending Imports"], {"items": [copied, moved], "collections": cols})
    assert {i["item_key"]: bool(i.get(REFERENCE)) for i in items} == {"C": True, "M": False}
    assert [i["item_key"] for i in learning(items)] == ["M"]
