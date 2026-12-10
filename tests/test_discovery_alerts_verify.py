"""The Scholar Alerts sender check."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from zotwise.discovery.alerts.parse import PARSED, REJECTED, parse_cached, parse_message
from zotwise.discovery.alerts.verify import (GMAIL_HOST, ICLOUD_HOST, TRUSTED_AUTHSERV, parse_auth_results,
                                              sender_ok, verify, verify_headers)
from zotwise.discovery.store import open_store, store_path

FIXTURES = Path(__file__).parent / "fixtures" / "scholar_alerts"
T0 = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)
GOOD_FROM = "Google Scholar Alerts <scholaralerts-noreply@google.com>"
GOOD_AR = "mx.google.com; dkim=pass header.i=@google.com header.d=google.com"

FORGED = {
    "forged_display_name": "from",
    "forged_lookalike": "from",
    "forged_two_addresses": "from",
    "forged_two_from_headers": "from",
    "forged_no_auth_results": "no_auth_results",
    "forged_dkim_fail": "dkim_fail",
    "forged_dkim_other_domain": "dkim_domain",
    "forged_pass_below_fail": "dkim_fail",
    "forged_other_authserv": "not_trusted_verdict",
}


@pytest.mark.parametrize("name,reason", sorted(FORGED.items()))
def test_each_forged_fixture_is_rejected_with_its_reason_and_writes_no_listing(name, reason):
    raw = (FIXTURES / f"{name}.eml").read_bytes()
    assert b"gse_alrt_title" in raw            # real-markup listings inside
    m = parse_message(raw)
    assert (m.status, m.reject_reason, m.listings) == (REJECTED, reason, [])


@pytest.mark.parametrize("name", ["rel_author_pdf", "art_author", "kw_query", "cit_alert"])
def test_the_synthetic_alerts_pass(name):
    m = parse_message((FIXTURES / f"{name}.eml").read_bytes())
    assert m.status == PARSED and m.reject_reason is None
    assert m.authserv_id == "mx.google.com" and m.dkim_domains == ("google.com",)


@pytest.mark.parametrize("value,ok", [
    (GOOD_FROM, True),
    ("scholaralerts-noreply@google.com", True),
    ("SCHOLARALERTS-NOREPLY@GOOGLE.COM", True),
    ("=?UTF-8?B?R29vZ2xlIFNjaG9sYXI=?= <scholaralerts-noreply@google.com>", True),
    ('"scholaralerts-noreply@google.com" <someone@example.org>', False),
    ("someone@example.org (scholaralerts-noreply@google.com)", False),
    ("Scholar <scholaralerts-noreply@google.com.evil.example>", False),
    ("scholaralerts-noreply@google.com, someone@example.org", False),
    ("", False),
])
def test_exact_sender(value, ok):
    assert sender_ok([value]) is ok


def test_two_from_headers_fail_even_when_both_are_the_sender():
    assert not sender_ok([GOOD_FROM, GOOD_FROM])
    assert not sender_ok([])


def test_parse_auth_results_reads_comments_props_and_versions():
    serv, results = parse_auth_results(
        "mx.google.com (a comment; with semicolons);\r\n       dkim=pass (test mode) header.i=@google.com "
        "header.s=20230601 header.b=AbC;\r\n       spf=pass (google.com: domain of x) smtp.mailfrom=x@y.example; "
        'dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=google.com; dkim/1=pass header.d="scholar.google.com"')
    assert serv == "mx.google.com"
    assert [(m, r) for m, r, _ in results] == [("dkim", "pass"), ("spf", "pass"), ("dmarc", "pass"), ("dkim", "pass")]
    assert results[0][2]["header.i"] == "@google.com" and results[3][2]["header.d"] == "scholar.google.com"


def test_scholar_google_com_counts_and_domains_are_reported():
    v = verify_headers([GOOD_FROM], ["mx.google.com; dkim=pass header.d=scholar.google.com"], GMAIL_HOST)
    assert v.ok and v.dkim_domains == ("scholar.google.com",)
    v = verify_headers([GOOD_FROM], ["mx.google.com; dkim=pass header.i=@scholar.google.com"], GMAIL_HOST)
    assert v.ok
    # One google.com pass among others is enough; the other domain is still reported.
    v = verify_headers([GOOD_FROM], ["mx.google.com; dkim=pass header.d=example.org; dkim=pass header.d=google.com"],
                       GMAIL_HOST)
    assert v.ok and v.dkim_domains == ("example.org", "google.com")


def test_arc_and_dkim_signature_are_not_trusted_alone():
    raw = (f"ARC-Authentication-Results: i=1; {GOOD_AR}\r\nDKIM-Signature: v=1; d=google.com; b=x\r\n"
           f"From: {GOOD_FROM}\r\nSubject: s\r\n\r\nbody\r\n").encode()
    assert verify(raw).reason == "no_auth_results"


def test_the_trusted_server_is_per_host_from_config_not_the_message():
    # Gmail's verdict read from an iCloud account is not trusted, and iCloud's read from Gmail is not either.
    assert TRUSTED_AUTHSERV[ICLOUD_HOST] == frozenset({"dkim-verifier.icloud.com"})
    assert verify_headers([GOOD_FROM], ICLOUD_AR, GMAIL_HOST).reason == "not_trusted_verdict"
    v = verify_headers([GOOD_FROM], [GOOD_AR], ICLOUD_HOST)
    assert (v.reason, v.authserv_id, v.dkim_domains) == ("not_trusted_verdict", "mx.google.com", ("google.com",))
    assert verify_headers([GOOD_FROM], [GOOD_AR], "imap.unknown.example").reason == "not_trusted_verdict"


def _store(tmp_path, names, host=None):
    conn = open_store(store_path(tmp_path))
    for i, name in enumerate(names):
        rel = Path("discovery") / "alerts_raw" / "tag" / "2021-08" / f"1-{i}.eml"
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes((FIXTURES / f"{name}.eml").read_bytes())
        conn.execute("INSERT INTO alert_messages (msg_uid, account, uidvalidity, uid, path, alert_date, host) "
                     "VALUES (?, 'tag', 1, ?, ?, '2021-08-12T00:00:00+00:00', ?)", (f"tag-1-{i}", i, str(rel), host))
    conn.commit()
    return conn


# The shape of every cached iCloud alert (2026-11-26): iCloud's five headers above the forwarding Gmail's.
ICLOUD_AR = ["bimi.icloud.com; bimi=none", "arc.icloud.com; arc=pass",
             "dmarc.icloud.com; dmarc=pass header.from=google.com",
             "dkim-verifier.icloud.com; dkim=pass (2048-bit key) header.d=google.com header.i=@google.com",
             "spf.icloud.com; spf=pass (spf.icloud.com: domain designates ip) smtp.mailfrom=a.example",
             GOOD_AR]


def test_icloud_verdict_is_read_from_its_dkim_verifier_header_in_its_own_block():
    v = verify_headers([GOOD_FROM], ICLOUD_AR, ICLOUD_HOST)
    assert (v.reason, v.authserv_id, v.dkim_domains) == (None, "dkim-verifier.icloud.com", ("google.com",))
    failed = list(ICLOUD_AR)
    failed[3] = "dkim-verifier.icloud.com; dkim=fail header.d=google.com"
    assert verify_headers([GOOD_FROM], failed, ICLOUD_HOST).reason == "dkim_fail"
    # Without iCloud's own dkim-verifier header, a pass further down (outside its block) is never read.
    forged = ICLOUD_AR[:3] + ICLOUD_AR[4:] + [ICLOUD_AR[3]]
    assert verify_headers([GOOD_FROM], forged, ICLOUD_HOST).reason == "not_trusted_verdict"
    # A first header that is not iCloud's own: nothing below it is read.
    assert verify_headers([GOOD_FROM], ["evil.example; dkim=pass header.d=google.com"] + ICLOUD_AR,
                          ICLOUD_HOST).reason == "not_trusted_verdict"
    # iCloud's own fail above a forged pass with the same authserv-id: the topmost one decides.
    assert verify_headers([GOOD_FROM], failed[:4] + [ICLOUD_AR[3]] + failed[4:], ICLOUD_HOST).reason == "dkim_fail"


def test_an_icloud_row_with_only_gmails_header_is_rejected(tmp_path):
    conn = _store(tmp_path, ["kw_query"], host=ICLOUD_HOST)
    report = parse_cached(conn, tmp_path, T0)
    assert report.rejected == 1 and report.rejected_by == {"not_trusted_verdict": 1}
    row = conn.execute("SELECT status, reject_reason, authserv_id FROM alert_messages").fetchone()
    assert tuple(row) == ("rejected", "not_trusted_verdict", "mx.google.com")


def test_version_1_reparse_drops_listings_and_sightings_of_a_newly_rejected_message(tmp_path):
    conn = _store(tmp_path, ["kw_query", "forged_display_name"])
    # A version 1 store: the forged message was parsed (version 1 had a substring sender test), its listings
    # linked, sighted and matched; the genuine one matched too.
    parse_cached(conn, tmp_path, T0, version=1)
    conn.execute("UPDATE alert_messages SET status = 'parsed', listings = 1 WHERE msg_uid = 'tag-1-1'")
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, raw_title, cand_id, match) "
                 "VALUES ('tag-1-1', 0, 'Forged', 50, 'crossref')")
    conn.execute("UPDATE alert_listings SET cand_id = 40 + idx, match = 'crossref', doi = '10.1/x' "
                 "WHERE msg_uid = 'tag-1-0'")
    conn.executemany("INSERT INTO sightings (cand_id, feed, detail, run_id) VALUES (?, 'scholar_alert', ?, 'r')",
                     [(50, "tag-1-1"), (40, "tag-1-1"), (40, "tag-1-0")])
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, run_id) VALUES (51, 'journal', '1234-5678', 'r')")
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, run_id) VALUES (51, 'scholar_alert', 'tag-1-1', 'r')")
    conn.commit()
    report = parse_cached(conn, tmp_path, T0)       # the version bump makes both due
    assert (report.parsed, report.rejected, report.rejected_by) == (1, 1, {"from": 1})
    assert report.retired == 1                         # 50 lost its only sighting; 40 and 51 keep one
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE msg_uid = 'tag-1-1'").fetchone()[0] == 0
    left = {(r[0], r[1]) for r in conn.execute("SELECT cand_id, detail FROM sightings")}
    assert left == {(40, "tag-1-0"), (51, "1234-5678")}
    kept = conn.execute("SELECT COUNT(*) FROM alert_listings WHERE msg_uid = 'tag-1-0' AND match = 'crossref' "
                        "AND doi = '10.1/x'").fetchone()[0]
    assert kept == 10


def test_status_lists_rejected_by_year_warns_on_missing_headers_and_shows_authserv_ids(tmp_path, monkeypatch):
    from zotwise.config import Config, account_tag
    from zotwise import console
    from zotwise.discovery.alerts.command import status_lines
    user = "alerts@example.org"
    conn = _store(tmp_path, ["kw_query"] + ["forged_no_auth_results"] * 3 + ["forged_other_authserv"])
    conn.execute("UPDATE alert_messages SET account = ?", (account_tag(user),))
    conn.commit()
    parse_cached(conn, tmp_path, T0)
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path, scholar_imap_user=user)
    text = "\n".join(status_lines(cfg, conn))
    assert "parsed 1, unparsed 0, not_alert 0, rejected 4, not parsed yet 0" in text
    assert "rejected 2021: no_auth_results 3, not_trusted_verdict 1" in text
    assert "WARNING 2021: most messages have no Authentication-Results header (3 of 5)" in text
    assert "imap.gmail.com: authserv-ids on rejected messages: (none) 3, mx.evil.example 1" in text
    assert user not in text and "tag-1-1" not in text and "tag-1-4" not in text
    token = console._verbose.set(True)
    try:
        assert "rejected: tag-1-1, tag-1-2, tag-1-3, tag-1-4" in "\n".join(status_lines(cfg, conn))
    finally:
        console._verbose.reset(token)


def test_a_scrubbed_icloud_copy_keeps_the_receiver_block_and_still_passes():
    from zotwise.discovery.alerts.scrub import scrub_message
    raw = (FIXTURES / "kw_query.eml").read_bytes()
    head, _, body = raw.partition(b"\n\n")
    lines = [ln for ln in head.split(b"\n") if not ln.lower().startswith(b"authentication-results")]
    ar = [f"Authentication-Results: {v}".encode() for v in ICLOUD_AR]
    out = scrub_message(b"\n".join(ar + lines) + b"\n\n" + body, [])
    assert verify(out, ICLOUD_HOST).ok
    assert out.count(b"Authentication-Results:") == 5 and b"spf.icloud.com" in out and b"mx.google.com" not in out
