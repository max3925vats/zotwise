"""`discovery explore triage`: one spend tracker for the whole run, the start line naming the cap, the triage
report printed, and a chunk that stops (an exit code, or a reason with code 0) ends the run."""

from typing import Any, List

import pytest

from zotwise.discovery.explore import command as explore_command
from zotwise.discovery.explore import triage as explore_triage
from zotwise.discovery.triage.run import Totals

from test_explore_dry_runs import _dry, pulled  # noqa: F401


class FakeTriage:
    """Stands in for one chunk's `triage()`: records the spend each chunk got and answers from `answers`."""

    def __init__(self, answers: List[Totals]) -> None:
        self.answers = answers
        self.spends: List[Any] = []

    def __call__(self, ctx, cfg, run_id, opts, out, extractor, client_factory, rows=None, spend=None):
        self.spends.append(spend)
        t = self.answers.pop(0) if self.answers else Totals()
        t.due = len(rows or [])
        t.by_route["batch_api"] += len(rows or [])
        return t


@pytest.fixture
def one_paper_chunks(monkeypatch):
    # One paper a chunk, so the run's three papers above the bar make three chunks; the gate never stops it.
    monkeypatch.setattr(explore_command, "chunks", lambda rows: [[r] for r in rows])
    monkeypatch.setattr(explore_triage.Gate, "stop", lambda self: None)


def _run(monkeypatch, fake: FakeTriage, *more: str):
    monkeypatch.setattr(explore_command, "triage", fake)
    return _dry(["explore", "triage", "MM", "-r", "batch_api", *more], monkeypatch)


def test_one_spend_covers_every_chunk_and_the_start_line_names_the_cap(pulled, monkeypatch,  # noqa: F811
                                                                       one_paper_chunks):
    cfg, _ = pulled
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake)
    assert code == 0, text
    assert len(fake.spends) == 3
    assert fake.spends[0] is not None and all(s is fake.spends[0] for s in fake.spends)
    assert fake.spends[0].cap == cfg.api_usd_cap_per_run
    assert f"USD cap ${cfg.api_usd_cap_per_run:g}" in text and "no USD cap set" not in text
    assert "Triaged: 3 of 3 due (subscription 0, Batch API 3)" in text


def test_a_chunk_stopped_with_code_0_ends_the_run_and_the_report_says_why(pulled, monkeypatch,  # noqa: F811
                                                                          one_paper_chunks):
    # The one stop triage gives with code 0: a Batch API batch that has not ended in the wait (a dollar cap that
    # leaves papers out is exit 3, below).
    why = "a Batch API batch has not ended; the next run resumes it"
    fake = FakeTriage([Totals(), Totals(stopped=why)])
    code, text = _run(monkeypatch, fake)
    assert len(fake.spends) == 2
    assert code == 1, text
    assert f"Stopped: {why}" in text
    assert "Triaged: 2 of 3 due" in text


def test_a_chunk_with_an_exit_code_ends_the_run_with_that_code(pulled, monkeypatch, one_paper_chunks):  # noqa: F811
    fake = FakeTriage([Totals(code=3, stopped="5-hour cap")])
    code, text = _run(monkeypatch, fake)
    assert len(fake.spends) == 1 and code == 3, text
    assert "Stopped: 5-hour cap" in text


def test_a_run_stopped_at_its_whole_run_dollar_cap_exits_3_and_starts_no_more_chunks(pulled, monkeypatch,  # noqa: F811
                                                                                   one_paper_chunks):
    # The whole run's cap left a paper out: the run stops before its work is done, as a usage cap does.
    fake = FakeTriage([Totals(), Totals(left_out=1)])
    code, text = _run(monkeypatch, fake)
    assert len(fake.spends) == 2
    assert code == 3, text
    assert "Stopped:" in text and "USD cap" in text


def test_usd_cap_sets_this_runs_own_cap(pulled, monkeypatch, one_paper_chunks):  # noqa: F811
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake, "--usd-cap", "3.5")
    assert code == 0, text
    assert fake.spends[0].cap == 3.5 and "USD cap $3.5" in text


def test_a_usd_total_from_the_app_lowers_the_runs_cap(pulled, monkeypatch, one_paper_chunks):  # noqa: F811
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake, "--usd-total", "2")
    assert code == 0, text
    assert fake.spends[0].cap == 2 and "USD cap $2" in text
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake, "--usd-cap", "3.5", "-U", "9")
    assert code == 0, text
    assert fake.spends[0].cap == 3.5


def test_a_negative_usd_cap_is_refused(pulled, monkeypatch, one_paper_chunks):  # noqa: F811
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake, "--usd-cap", "-1")
    assert code == 2 and fake.spends == []



def test_on_the_subscription_a_start_line_with_a_dollar_cap_says_it_is_the_fallbacks():
    # Explore triage (and every run whose fallback may spend) passes the cap on the subscription route: the line
    # says the subscription route can still spend, after a real usage limit, up to that cap.
    from zotwise.run_lines import start_line
    line = start_line("m", "medium", "subscription", 20.0)
    assert line.endswith("; Batch API fallback after a real usage limit, USD cap $20")
    assert "USD" not in start_line("m", "medium", "subscription")


# A real usage-limit rejection on the subscription: the rest goes to the Batch API only with triage_fallback on.

def _limited(pulled, monkeypatch, fallback):  # noqa: F811
    import io
    from dataclasses import replace
    from zotwise import sessions
    from zotwise.discovery import command
    from related_fakes import FakeFactory
    from triage_fakes import FakeClient, FakeTriage
    from test_usage_caps_runs import usage_log
    cfg, _ = pulled
    cfg = replace(cfg, triage_fallback=fallback)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(explore_triage.Gate, "stop", lambda self: None)
    usage_log(cfg.data_dir, 0.2, 0.3)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    fake, client = FakeTriage(mode="limit"), FakeClient(polls_before_end=0)
    out = io.StringIO()
    code = command.discovery_main(["explore", "triage", "MM"], out, factory=FakeFactory(), extractor=fake,
                                  client_factory=lambda: client)
    return code, out.getvalue(), fake, client


def test_on_the_subscription_a_real_limit_goes_to_the_batch_api_with_the_fallback_on(pulled, monkeypatch):  # noqa: F811
    code, text, fake, client = _limited(pulled, monkeypatch, "batch_api")
    assert len(fake.calls) == 1 and len(client.created) == 1, text
    assert code == 0, text


def test_on_the_subscription_a_real_limit_with_the_fallback_off_sends_nothing(pulled, monkeypatch):  # noqa: F811
    code, text, fake, client = _limited(pulled, monkeypatch, "none")
    assert len(fake.calls) == 1 and client.created == [], text
    assert code == 3, text


def test_a_run_that_gives_way_to_a_scheduled_run_exits_0(pulled, monkeypatch):  # noqa: F811
    # Giving way to the weekly run (its window, or a run waiting for the discovery lock) is a clean stop: 0, as in
    # every command, before the first chunk or between chunks; the run says so and resumes when started again.
    monkeypatch.setattr(explore_command, "chunks", lambda rows: [[r] for r in rows])
    answers = iter([None, "gave way to weekly run, waiting for the discovery lock"])
    monkeypatch.setattr(explore_triage.Gate, "stop", lambda self: next(answers, "x"))
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake)
    assert code == 0 and len(fake.spends) == 0, text
    assert "gave way to weekly run" in text


def test_a_run_that_gives_way_between_chunks_exits_0(pulled, monkeypatch):  # noqa: F811
    monkeypatch.setattr(explore_command, "chunks", lambda rows: [[r] for r in rows])
    answers = iter([None, None, "inside the weekly run's window"])
    monkeypatch.setattr(explore_triage.Gate, "stop", lambda self: next(answers, "x"))
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake)
    assert code == 0 and len(fake.spends) == 1, text
    assert "Stopped: inside the weekly run's window" in text


@pytest.mark.parametrize("limit", ["0", "-1"])
def test_an_explore_triage_limit_below_one_is_refused(pulled, monkeypatch, limit):  # noqa: F811
    fake = FakeTriage([])
    code, text = _run(monkeypatch, fake, "--limit", limit)
    assert code == 2 and "--limit must be at least 1" in text
    assert fake.spends == []


@pytest.mark.parametrize("what", ["missing", "refused"])
def test_a_missing_or_refused_api_key_exits_2_as_not_signed_in(pulled, monkeypatch, what):  # noqa: F811
    # The real triage on the Batch API route: a key the Keychain lacks, or one the API refuses, stops the run as
    # not signed in (2), with the line that says how to store a new key.
    import io
    from zotwise.discovery import command
    from zotwise.discovery.triage.apikey import MISSING, REJECTED
    from related_fakes import FakeFactory
    from triage_fakes import FakeClient, FakeTriage as FakeSessions
    from test_discovery_backlog_triage import _no_key_in_keychain
    monkeypatch.setattr(explore_triage.Gate, "stop", lambda self: None)
    if what == "missing":
        factory = _no_key_in_keychain
    else:
        client = FakeClient(fail=("count_tokens", 401))
        factory = lambda: client       # noqa: E731
    import contextlib
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:     # alerts go to stderr
        code = command.discovery_main(["explore", "triage", "MM", "-r", "batch_api"], out, factory=FakeFactory(),
                                      extractor=FakeSessions(), client_factory=factory)
    text = out.getvalue() + err.getvalue()
    assert code == 2, text
    assert (MISSING if what == "missing" else REJECTED) in text
