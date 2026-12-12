"""The discovery run's live progress: when lines print, the time left, the per-service request counts."""

import io

from zotwise.console import run_console, say
from zotwise.discovery.progress import Ticker, duration, left, requests_text, since
from zotwise.net.hosts import OPENALEX_NO_KEY, OPENALEX_WITH_KEY, host, page_profile, requests_by_service, \
    reset_hosts


def _ticker(total=1000):
    clock = [0.0]
    out = io.StringIO()
    t = Ticker("enrichment", "looked up", total, out, clock=lambda: clock[0], reading=lambda: {"openalex": 3})
    return t, clock, out


def test_a_line_every_hundred_items_or_five_minutes_and_none_at_the_end():
    t, clock, out = _ticker()
    for done in range(1, 100):
        t.tick(done, 0)
    assert out.getvalue() == ""
    clock[0] = 10.0
    t.tick(100, 90)
    t.tick(150, 140)
    clock[0] = 400.0           # five minutes since the last line, without a new hundred
    t.tick(160, 150)
    t.tick(1000, 900)          # the last item: the step's own line follows instead
    lines = out.getvalue().splitlines()
    assert [ln.split(" looked")[0] for ln in lines] == ["enrichment 100 of 1,000", "enrichment 160 of 1,000"]
    assert lines[0].endswith("90 found; requests none; about 2 min left")


def test_time_left_and_durations():
    assert left(20) == "under a minute left" and left(25 * 60) == "about 25 min left"
    assert left(3 * 3600 + 600) == "about 3 h left"
    assert duration(59) == "59 s" and duration(3600) == "1 h" and duration(3660) == "1 h 1 min"


def test_requests_per_service_merge_keys_and_pages():
    reset_hosts()
    before = requests_by_service()
    for profile in (OPENALEX_WITH_KEY, OPENALEX_NO_KEY, page_profile("www.example.org"),
                    page_profile("pubs.example.com")):
        with host(profile).slot("get"):
            pass
    assert since(before) == {"openalex": 2, "pages": 2}
    assert requests_text({"openalex": 2, "pages": 2, "arxiv": 0}) == "openalex 2, pages 2"
    reset_hosts()


def test_quiet_hides_the_lines(tmp_path):
    import contextvars
    from zotwise.console import take_flags

    def run(flags):
        take_flags(flags)
        out = io.StringIO()
        with run_console(tmp_path, "run-1", out):
            Ticker("preprints", "looked up", 500, clock=lambda: 0.0, reading=dict).tick(100, 3)
            say("Stored 5 candidates")       # --quiet keeps only a run's last line
        return out.getvalue()
    assert "preprints 100 of 500" in contextvars.copy_context().run(run, [])
    assert "preprints 100 of 500" not in contextvars.copy_context().run(run, ["--quiet"])
