"""`zotwise discovery alerts ...`: output, no address anywhere, the scrubber."""

import contextlib
import io
import json
import subprocess
from email.message import EmailMessage
from pathlib import Path

import pytest

from zotwise import console
from zotwise.config import REPO_ROOT, Config, account_tag
from zotwise.discovery import command
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.alerts.parse import PARSED, parse_message
from zotwise.discovery.alerts.scrub import FixtureError, scrub_message, write_fixture
from zotwise.discovery.store import open_store, store_path

from discovery_fakes import KEY, MAILTO, FakeWeb, crossref_page, openalex_page, openalex_work
from test_discovery_alerts_imap import FakeImap
from test_discovery_alerts_match import _no_waiting  # noqa: F401

REAL = "someone.real@mail.test"
MAIN = "older.inbox@mail.test"
FIXTURES = Path(__file__).parent / "fixtures" / "scholar_alerts"


def _cfg(tmp_path, monkeypatch, user=REAL, backlog=(MAIN,)) -> Config:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", crossref_mailto=MAILTO,
                 openalex_api_key=KEY, scholar_imap_user=user, scholar_imap_backlog_users=tuple(backlog))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(imap_mod, "keychain_password", lambda u, **k: "app password 1234")
    return cfg


def _main(argv):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _fetch_fixtures(monkeypatch, names=("rel_author_pdf", "kw_query", "unknown_markup")):
    imap = FakeImap({i + 1: (FIXTURES / f"{n}.eml").read_bytes() for i, n in enumerate(names)})
    monkeypatch.setattr(imap_mod, "_default_connect", lambda *a: imap)
    return imap


def test_fetch_parse_status_without_any_address(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    _fetch_fixtures(monkeypatch)
    code, text = _main(["alerts", "fetch", "--since", "2021-08-01", "--until", "2021-10-31"])
    tag = account_tag(REAL)
    assert code == 0 and f"account {tag}: mailbox [Gmail]/All Mail, 3 alert messages in range" in text
    assert "(weekly)" in text and "01-Aug-2021" not in text
    code, text2 = _main(["alerts", "parse"])
    assert code == 0 and "parsed 2 (12 listings), unparsed 1, not an alert 0" in text2
    code, text3 = _main(["alerts", "status"])
    assert code == 0
    assert f"  account {tag} (weekly): 3 messages cached (2021 3)" in text3
    assert "    parsed 2, unparsed 1, not_alert 0, rejected 0, not parsed yet 0" in text3
    assert ("    listings 12: doi_in_url 0, id_converted 0, page 0, crossref 0, ignored 0, unmatched 0, "
            "not matched yet 12") in text3
    assert f"account {account_tag(MAIN)} (backlog): 0 messages cached" in text3
    assert "unparsed: " not in text3
    token = console._verbose.set(True)
    try:
        _, verbose = _main(["alerts", "status"])
    finally:
        console._verbose.reset(token)
    assert f"unparsed: {tag}-7-3" in verbose
    for out in (text, text2, text3, verbose):
        assert REAL not in out and MAIN not in out and "app password" not in out
    logs = "".join(p.read_text() for p in (cfg.data_dir / "logs").rglob("*.log"))
    assert REAL not in logs and "app password" not in logs


def test_fetch_backlog_and_all_accounts(tmp_path, monkeypatch):
    _cfg(tmp_path, monkeypatch)
    _fetch_fixtures(monkeypatch, ("kw_query",))
    code, text = _main(["alerts", "fetch", "--account", "all", "--since", "2021-09-01", "--until", "2021-09-30"])
    assert code == 0 and "(weekly)" in text and "(backlog)" in text
    _cfg(tmp_path / "b", monkeypatch, user="", backlog=())
    code, text = _main(["alerts", "fetch"])
    assert code == 1 and "no weekly account set" in text


def test_match_command(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    _fetch_fixtures(monkeypatch, ("rel_author_pdf",))
    _main(["alerts", "fetch", "--since", "2021-08-01", "--until", "2021-08-31"])
    _main(["alerts", "parse"])

    def openalex(path, params):
        return openalex_page([openalex_work("W1", "10.1101/2021.07.15.452481", title="Supplementary data")])

    # The preprint's published version is looked for at bioRxiv's API and Crossref; neither has one here.
    web = FakeWeb({"api.openalex.org": openalex, "api.crossref.org": lambda p, q: crossref_page([], None),
                   "api.biorxiv.org": lambda p, q: {"collection": []}, "api.datacite.org": lambda p, q: 404,
                   "www.ebi.ac.uk": lambda p, q: {"resultList": {"result": []}}})
    monkeypatch.setattr("urllib.request.urlopen", web)
    code, text = _main(["alerts", "match"])
    assert code == 0 and "doi_in_url 1, id_converted 0, page 0, crossref 0, ignored 0, unmatched 1" in text
    assert "still to match 0" in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE match IS NULL").fetchone()[0] == 0


def test_discovery_status_gains_one_alerts_line(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": []}))
    _fetch_fixtures(monkeypatch, ("kw_query",))
    _main(["alerts", "fetch", "--since", "2021-09-01", "--until", "2021-09-30"])
    _main(["alerts", "parse"])
    code, text = _main(["status"])
    assert code == 0
    assert "Scholar Alerts: on; 1 messages cached (0 unparsed), 10 listings (matched 0, unmatched 0, ignored 0, not matched yet 10)" in text


def _real_like() -> bytes:
    msg = EmailMessage()
    msg["Authentication-Results"] = ("mx.google.com; dkim=pass header.i=@google.com header.d=google.com header.s=20230601 "
                                     "header.b=TOKENB; spf=pass (google.com: domain of x designates 1.2.3.4) "
                                     f"smtp.mailfrom={REAL}; dmarc=pass (p=REJECT) header.from=google.com")
    msg["Authentication-Results"] = "evil.example; dkim=pass header.d=google.com"
    msg["DKIM-Signature"] = "v=1; a=rsa-sha256; d=google.com; b=SIGTOKEN"
    msg["From"] = "Google Scholar Alerts <scholaralerts-noreply@google.com>"
    msg["To"] = REAL
    msg["Delivered-To"] = REAL
    msg["Received"] = f"by 2002:a05 with SMTP id x for <{REAL}>"
    msg["Return-Path"] = "<3abc@scholar-alerts.bounces.google.com>"
    msg["X-Google-Smtp-Source"] = "AGHT+secret"
    msg["ARC-Seal"] = "i=1; a=rsa-sha256; t=1; cv=none; b=secret"
    msg["Message-ID"] = "<000000000000abcdef@google.com>"
    msg["Subject"] = "Ada Quill - new articles"
    msg["Date"] = "Thu, 12 Aug 2021 10:15:00 -0700"
    href = ("https://scholar.google.com/scholar_url?url=https://example.org/a&amp;hl=en&amp;sa=X&amp;d=12345&amp;"
            "ei=EIEI&amp;scisig=SIGSIG&amp;oi=scholaralrt&amp;hist=HISTHIST&amp;html=&amp;folt=art")
    html = (f'<h3><a href="{href}" class="gse_alrt_title">A real looking title</a></h3>'
            '<div style="color:#006621">A Quill - Nature, 2021</div><div class="gse_alrt_sni">Words</div>'
            '<a href="https://scholar.google.com/citations?update_op=email_library_add&amp;info=INFOINFO&amp;'
            'citsig=CITCIT">Save</a> This message was sent because you are following new articles by <a href="x">'
            f'Ada Quill</a>. <a href="https://scholar.google.com/scholar_alerts?view_op=list_alerts&amp;email_for_op='
            f'{REAL.replace("@", "%40")}&amp;alert_id=ALERTID">List alerts</a> Sent to {REAL}.')
    msg.set_content(html, subtype="html", cte="quoted-printable")
    return bytes(msg)


def test_scrub_removes_tokens_addresses_and_headers():
    out = scrub_message(_real_like(), [REAL, MAIN])
    text = out.decode("utf-8", "replace")
    decoded = parse_message(out)
    assert decoded.status == PARSED and decoded.listings[0].title == "A real looking title"
    from email import message_from_bytes, policy
    msg = message_from_bytes(out, policy=policy.default)
    body = msg.get_body().get_content()
    for secret in ("SIGSIG", "HISTHIST", "EIEI", "12345", "INFOINFO", "CITCIT", "ALERTID", REAL,
                   REAL.replace("@", "%40"), "AGHT", "abcdef@google.com", "TOKENB", "SIGTOKEN", "1.2.3.4",
                   "REJECT", "evil.example"):
        assert secret not in body and secret not in text
    for header in ("To", "Delivered-To", "Received", "Return-Path", "X-Google-Smtp-Source", "ARC-Seal", "Message-ID",
                   "DKIM-Signature"):
        assert msg[header] is None
    # The first verdict header is kept, reduced to its authserv-id and dkim result; the one below it is dropped.
    assert [str(v).strip() for v in msg.get_all("Authentication-Results")] == [
        "mx.google.com; dkim=pass header.i=@google.com header.d=google.com"]
    assert "scisig=X" in body and "email_for_op=X" in body and "alerts@example.org" in body
    assert msg["Subject"] == "Ada Quill - new articles"


def test_fixture_command_writes_scrubbed_copy_and_refuses_repo(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    imap = FakeImap({1: _real_like()})
    monkeypatch.setattr(imap_mod, "_default_connect", lambda *a: imap)
    _main(["alerts", "fetch", "--since", "2021-08-01", "--until", "2021-08-31"])
    uid = f"{account_tag(REAL)}-7-1"
    code, text = _main(["alerts", "fixture", "--msg-uid", uid])
    path = cfg.data_dir / "discovery" / "alert_fixtures" / f"{uid}.eml"
    assert code == 0 and path.exists() and REAL.encode() not in path.read_bytes()
    code, text = _main(["alerts", "fixture", "--msg-uid", "nope-1-1"])
    assert code == 1 and "no cached message nope-1-1" in text
    # A data folder inside the repo that git does not ignore is refused before anything is read or written.
    inside = Config(vault_root=tmp_path, data_dir=REPO_ROOT / "tests" / "not-a-data-dir",
                    scholar_imap_user=REAL)

    def not_ignored(args, **kw):
        assert args[:3] == ["git", "-C", str(REPO_ROOT)]
        return subprocess.CompletedProcess(args, 1)
    with pytest.raises(FixtureError, match="inside the repo"):
        write_fixture(inside, uid, runner=not_ignored)
    assert not (REPO_ROOT / "tests" / "not-a-data-dir").exists()


def test_a_scrub_that_leaves_an_address_writes_nothing(monkeypatch):
    import zotwise.discovery.alerts.scrub as scrub
    monkeypatch.setattr(scrub, "_replace_addresses", lambda text, addresses: text)
    with pytest.raises(FixtureError, match="still holds an account address"):
        scrub.scrub_message(_real_like(), [REAL])


def test_scrub_removes_tokens_from_leftover_headers():
    msg = message_from_bytes_default(_real_like())
    msg["List-Unsubscribe"] = ("<https://scholar.google.com/scholar_alerts?view_op=cancel_alert_options&"
                               "email_for_op=someone.real%40mail.test&alert_id=ALERTID&hl=en>")
    msg["X-Not-Dropped-But-Renamed"] = "kept"
    msg["List-Id"] = "<https://scholar.google.com/x?scisig=SIGSIG&hist=HISTHIST>"
    out = scrub_message(bytes(msg), [REAL])
    for secret in ("ALERTID", "SIGSIG", "HISTHIST", "someone.real"):
        assert secret not in out.decode("utf-8", "replace")
    unsub = str(message_from_bytes_default(out)["List-Unsubscribe"])
    assert "alert_id=X" in unsub and "view_op=cancel_alert_options" in unsub and "email_for_op=X" in unsub


@pytest.mark.parametrize("encoded", ["someone.real&#64;mail.test", "someone.real&#x40;mail.test",
                                     "someone.real&commat;mail.test"])
def test_an_html_entity_address_left_in_the_copy_writes_nothing(encoded):
    msg = message_from_bytes_default(_real_like())
    body = msg.get_body().get_content() + f" Contact {encoded}."
    msg.get_body().set_content(body, subtype="html")
    with pytest.raises(FixtureError, match="still holds an account address"):
        scrub_message(bytes(msg), [REAL])


def message_from_bytes_default(raw):
    from email import message_from_bytes, policy
    return message_from_bytes(raw, policy=policy.default)
