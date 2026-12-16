"""`discovery explore ... -n`: every subcommand reads, says what it would do, and writes nothing but its run log.

Each test builds a real store through a real pull (recorded OpenAlex, faked similar papers), takes a byte copy
of every file under the test folder, runs the dry run, and compares: the store, the vault, the locks and their
history must be the same; only the run's own log may be new. Nothing may be sent and no session started."""

import contextlib
import io
from pathlib import Path
from typing import Dict

import pytest

from zotwise.discovery import command
from zotwise.discovery.explore import fetch
from zotwise.discovery.store import open_store, store_path

from related_fakes import FakeFactory
from triage_fakes import write_hubs
from test_discovery_explore import _main, _setup, _similar


def snapshot(root: Path) -> Dict[str, bytes]:
    """Every file under `root` by its relative path, except the run logs (a dry run's one allowed write) and
    SQLite's -wal and -shm side files (a read-only open may touch them without changing the database)."""
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.endswith(("-wal", "-shm")):
            continue
        rel = p.relative_to(root)
        if rel.parts[:3] == ("data", "logs", "runs"):
            continue
        out[str(rel)] = p.read_bytes()
    return out


def _no_session(*_a, **_k):
    raise AssertionError("a dry run started a model session")


@pytest.fixture
def pulled(tmp_path, monkeypatch):
    """A store holding the explore run MM, pulled and scored, and its note."""
    cfg, web = _setup(tmp_path, monkeypatch, {"W900": 4, "W901": 5000, "W902": 2})
    monkeypatch.setattr(fetch, "similar_one", _similar)
    monkeypatch.setattr(fetch.LazyEngine, "get", lambda self: object())
    code, text = _main(["explore", "--collection", "Multimodal", "--name", "MM"])
    assert code == 0, text
    write_hubs(cfg)
    web.requests.clear()
    return cfg, web


def _no_client():
    raise AssertionError("a dry run made an Anthropic client")


def _dry(argv, monkeypatch):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out, factory=FakeFactory(), extractor=_no_session, client_factory=_no_client)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


@pytest.mark.parametrize("argv", [
    ["explore", "--collection", "Multimodal", "-n"],
    ["explore", "--collection", "Multimodal", "--name", "MM", "-n"],
    ["explore", "--collection", "Multimodal", "--estimate", "--dry-run"],
    ["explore", "--recent", "30", "-n"],
    ["explore", "list", "-n"],
    ["explore", "show", "MM", "-n"],
    ["explore", "triage", "MM", "-n"],
    ["explore", "triage", "MM", "-r", "batch_api", "-l", "5", "-n"],
    ["explore", "migrate", "-n"],
])
def test_every_explore_dry_run_leaves_the_store_and_vault_as_they_were(pulled, monkeypatch, argv):
    cfg, web = pulled
    root = cfg.data_dir.parent
    before = snapshot(root)
    code, text = _dry(argv, monkeypatch)
    assert code == 0, text
    assert web.requests == []
    after = snapshot(root)
    assert sorted(after) == sorted(before)
    changed = [k for k in before if before[k] != after[k]]
    assert changed == []


def test_explore_start_dry_run_says_what_it_would_pull(pulled, monkeypatch):
    code, text = _dry(["explore", "--collection", "Multimodal", "--name", "MM", "-n"], monkeypatch)
    assert code == 0, text
    assert "3 seeds, 2 items skipped" in text
    assert "Run name: MM (continues where it stopped)" in text
    # Every seed was asked through today by the pull, so a real run asks nothing more.
    assert "dry run: nothing sent, nothing pulled, nothing written" in text


def test_explore_start_dry_run_on_a_fresh_store_counts_what_it_would_ask(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {})
    open_store(store_path(cfg.data_dir)).close()          # an empty store, as the first run would find
    before = snapshot(tmp_path)
    code, text = _dry(["explore", "--collection", "Multimodal", "-n"], monkeypatch)
    assert code == 0, text
    assert web.requests == [] and snapshot(tmp_path) == before
    assert "Run name: Multimodal 2026-" in text
    assert "3 seeds without a known OpenAlex ID" in text
    assert "Similar (Semantic Scholar and PubMed): up to 500 a seed, at most 1,500 from 3 seeds" in text


def test_explore_dry_run_without_a_store_says_so_and_creates_none(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {})
    code, text = _dry(["explore", "--collection", "Multimodal", "-n"], monkeypatch)
    assert code == 1 and "no discovery store yet" in text
    assert not store_path(cfg.data_dir).exists()
    code, text = _dry(["explore", "triage", "MM", "-n"], monkeypatch)
    assert code == 1 and "no discovery store yet" in text
    assert not store_path(cfg.data_dir).exists() and web.requests == []


def test_explore_triage_dry_run_says_what_is_due_and_the_cap(pulled, monkeypatch):
    cfg, _ = pulled
    code, text = _dry(["explore", "triage", "MM", "-r", "batch_api", "-n"], monkeypatch)
    assert code == 0, text
    assert "above the bar still to triage" in text
    assert f"USD cap ${cfg.api_usd_cap_per_run:g}" in text
    assert "dry run: no model session, no Batch API request, nothing written" in text
    code, text = _dry(["explore", "triage", "Nope", "-n"], monkeypatch)
    assert code == 2 and "no explore run named 'Nope'" in text


def test_explore_triage_dry_run_shows_the_cap_a_dollar_total_leaves(pulled, monkeypatch):
    # The app's dollar field (-U) lowers the cap the dry run reports, as it does a real run's; a higher one does
    # not raise it, and --usd-cap sets it before -U is applied.
    cfg, _ = pulled
    low = cfg.api_usd_cap_per_run / 4
    code, text = _dry(["explore", "triage", "MM", "-r", "batch_api", "-n", "-U", f"{low:g}"], monkeypatch)
    assert code == 0 and f"USD cap ${low:g}" in text, text
    code, text = _dry(["explore", "triage", "MM", "-r", "batch_api", "-n", "-U", f"{cfg.api_usd_cap_per_run * 4:g}"],
                      monkeypatch)
    assert code == 0 and f"USD cap ${cfg.api_usd_cap_per_run:g}" in text, text
    code, text = _dry(["explore", "triage", "MM", "-r", "batch_api", "-n", "--usd-cap", "3.5", "-U", "2"],
                      monkeypatch)
    assert code == 0 and "USD cap $2" in text and "USD cap $3.5" not in text, text
