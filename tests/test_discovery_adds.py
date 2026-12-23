"""Ticked papers in weekly Discovery notes, added to Zotero through a fake local API. No network."""

import json
import os

import pytest
from dataclasses import replace
from datetime import date

from zotwise.discovery.adds import add_ticked, pdf_lines, waiting_for_pdf
from zotwise.discovery.adds.item import zotero_item
from zotwise.discovery.adds.run import Deps, ensure_zotero
from zotwise.discovery.labels import sync_labels
from zotwise.discovery.store import Candidate, upsert
from zotwise.net.http import NetworkError
from zotwise.zotero.localwrite import LocalWriter, ZoteroNotAnswering, writer

from sunday_fakes import NOW, add, config, item, labels, store

TODAY = date(2026, 12, 13)
SID = "server-1"


class FakeZotero:
    """Zotero's local API: GET /api/ gives the server ID, POSTs create collections and items."""

    def __init__(self, answering: bool = True) -> None:
        self.answering = answering
        self.created = []           # (path tail, record)
        self.n = 0

    def __call__(self, method, url, headers, body, timeout):
        if not self.answering:
            raise ZoteroNotAnswering("Zotero's local API does not answer (refused)")
        if method == "GET":
            return 200, {"Zotero-Server-ID": SID}, "{}"
        assert headers["Zotero-Server-ID"] == SID and headers["Zotero-API-Key"] == "KEY"
        assert headers["Zotero-Write-Token"]
        record = json.loads(body)[0]
        self.n += 1
        self.created.append((url.rsplit("/", 1)[-1], record))
        return 200, {}, json.dumps({"successful": {"0": {"key": f"NEW{self.n}"}}, "failed": {}})


class FakeCrossref:
    def __init__(self, down: bool = False) -> None:
        self.down = down
        self.asked = []

    def get(self, url, params):
        self.asked.append(url)
        if self.down:
            raise NetworkError("crossref down", outage=True)
        return {"message": {"volume": "12", "issue": "3", "page": "1-9", "publisher": "Elsevier",
                            "ISSN": ["0021-9673"]}}


def _keychain(args, **kw):
    class Done:
        returncode, stdout = 0, "KEY\n"
    return Done()


def _note(cfg, name, lines):
    folder = cfg.vault_root / cfg.discovery_dir
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("# Discovery\n\n## Read\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def _line(cid, title="Paper", box="x", doi="10.9/p"):
    link = f"[doi.org/{doi}](https://doi.org/{doi})" if doi else "No DOI."
    return f"- [{box}] **{title}** (J, 2026). Lee et al. {link} <!-- cand_id: {cid} -->\n  Why: x."


def _run(cfg, conn, zot, items=(), crossref=None, collections=()):
    return add_ticked(cfg, conn, list(items), list(collections), lambda: writer(zot, _keychain),
                      crossref or FakeCrossref(), TODAY)


def test_a_ticked_paper_is_added_once_into_its_collection(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(cid), _line(add(conn, "Other", doi="10.9/o"), "Other", " ",
                                                                   "10.9/o")])
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert [t for t, _ in zot.created] == ["collections", "items"]
    assert zot.created[0][1] == {"name": "zotwise discovery"}
    made = zot.created[1][1]
    assert made["itemType"] == "journalArticle" and made["collections"] == ["NEW1"] and made["DOI"] == "10.9/p"
    assert made["volume"] == "12" and made["pages"] == "1-9" and made["ISSN"] == "0021-9673"
    assert result.added == ["Paper"] and result.already == 0
    text = note.read_text()
    assert f"<!-- cand_id: {cid} --> added to Zotero, 2026-12-13" in text and text.count("added to Zotero") == 1
    assert "- [x] **Paper**" in text
    row = conn.execute("SELECT item_key, outcome, note_file FROM zotero_adds WHERE cand_id = ?", (cid,)).fetchone()
    assert tuple(row) == ("NEW2", "added", "Literature/Discovery/2026-11-22 Discovery.md")
    # A second pass finds nothing waiting.
    again = _run(cfg, conn, zot)
    assert len(zot.created) == 2 and again.added == [] and again.already == 0


def test_an_existing_collection_is_used(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    zot = FakeZotero()
    _run(cfg, conn, zot, collections=[{"key": "SUB", "name": "zotwise discovery", "parent_key": "TOP"},
                                      {"key": "COL", "name": "zotwise discovery", "parent_key": None}])
    assert [t for t, _ in zot.created] == ["items"] and zot.created[0][1]["collections"] == ["COL"]


def test_a_second_tick_in_another_note_is_not_added_again(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    _note(cfg, "2026-11-22 Discovery.md", [_line(cid)])
    later = _note(cfg, "2026-11-29 Discovery.md", [_line(cid)])
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert [t for t, _ in zot.created].count("items") == 1 and result.already == 1
    assert f"<!-- cand_id: {cid} --> already in Zotero" in later.read_text()
    # Ticked again in a third note, weeks later: still not added.
    third = _note(cfg, "2026-12-06 Discovery 2.md", [_line(cid)])
    _run(cfg, conn, zot)
    assert [t for t, _ in zot.created].count("items") == 1 and "already in Zotero" in third.read_text()


def test_already_in_zotero_by_doi_title_or_twin(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    by_doi = add(conn, "By DOI", doi="10.9/d")
    by_title = add(conn, "Same title here", doi=None)
    published = upsert(conn, Candidate("Published", doi="10.9/pub", preprint_doi="10.1101/pre",
                                       authors=({"family": "Lee"},)), "journal", "d", "r", NOW)
    preprint = upsert(conn, Candidate("A preprint", doi="10.1101/pre2", authors=({"family": "Lee"},)),
                      "journal", "d", "r", NOW)
    # Its published version, stored without merging (as while the preprint waits in a batch).
    conn.execute("INSERT INTO candidates (doi, title, preprint_doi, in_library) VALUES ('10.9/pub2', 'Its published "
                 "version', '10.1101/pre2', 0)")
    note = _note(cfg, "2026-11-22 Discovery.md",
                 [_line(by_doi, doi="10.9/d"), _line(by_title, "Same title here", doi=None),
                  _line(published, doi="10.9/pub"), _line(preprint, doi="10.1101/pre2")])
    library = [item("X", doi="10.9/D"), item("Same Title Here", surname="Lee"), item("Pre", doi="10.1101/pre"),
               item("Pub2", doi="10.9/pub2")]
    zot = FakeZotero()
    result = _run(cfg, conn, zot, items=library)
    assert zot.created == [] and result.already == 4 and result.added == []
    assert note.read_text().count("already in Zotero") == 4
    assert {r[0] for r in conn.execute("SELECT outcome FROM zotero_adds")} == {"already"}


def test_crossref_down_still_adds_from_the_store(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    zot = FakeZotero()
    result = _run(cfg, conn, zot, crossref=FakeCrossref(down=True))
    made = zot.created[-1][1]
    assert result.added == ["Paper"] and "volume" not in made and made["DOI"] == "10.9/p"


def test_feature_off_adds_nothing(tmp_path):
    cfg = replace(config(tmp_path), discovery_add_collection="")
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    before = note.read_text()
    zot = FakeZotero()
    _run(cfg, conn, zot)
    assert zot.created == [] and note.read_text() == before


def test_capital_x_counts_and_the_callout_and_c_tag_forms_are_read(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    a, b = add(conn, "Capital", doi="10.9/a"), add(conn, "Callout", doi="10.9/b")
    c = add(conn, "Tagged", doi="10.9/c")
    _note(cfg, "2026-11-22 Discovery.md", [_line(a, "Capital", "X", "10.9/a"), "> " + _line(b, "Callout", "x",
                                                                                          "10.9/b").replace("\n", "\n> "),
                                           f"- [x] **Tagged** `#c{c}`"])
    zot = FakeZotero()
    assert sorted(_run(cfg, conn, zot).added) == ["Callout", "Capital", "Tagged"]


def test_zotero_not_answering_leaves_the_ticks_waiting(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    before = note.read_text()
    result = _run(cfg, conn, FakeZotero(answering=False))
    assert result.waiting == 1 and "does not answer" in result.why_waiting
    assert note.read_text() == before and conn.execute("SELECT COUNT(*) FROM zotero_adds").fetchone()[0] == 0
    # Next time Zotero answers, it is added.
    assert _run(cfg, conn, FakeZotero()).added == ["Paper"]


def test_zotero_not_answering_still_marks_the_lines_that_need_no_write(tmp_path):
    # Only a tick that needs a write waits: one already in the library and one with no identifier are marked from
    # the last library snapshot, with Zotero closed.
    cfg = config(tmp_path)
    conn = store(cfg)
    fresh, known = add(conn, "Fresh", doi="10.9/f"), add(conn, "Known", doi="10.9/k")
    bare = add(conn, "No identifier at all", doi=None)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(fresh, "Fresh", doi="10.9/f"),
                                                  _line(known, "Known", doi="10.9/k"),
                                                  _line(bare, "No identifier at all", doi=None)])
    result = _run(cfg, conn, FakeZotero(answering=False), items=[item("K", doi="10.9/k")])
    text = note.read_text()
    assert result.waiting == 1 and result.already == 1 and result.added == []
    assert f"<!-- cand_id: {known} --> already in Zotero" in text
    assert f"<!-- cand_id: {bare} --> no identifier, not added" in text
    assert f"<!-- cand_id: {fresh} -->\n" in text


def test_unknown_tags_and_other_notes_are_left_alone(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(9999, doi="10.9/gone")])
    trial = _note(cfg, "Triage trial 2026-11-22.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert [x.title for x in result.left] == ["Paper"] and zot.created == []
    assert "added" not in note.read_text() and "added" not in trial.read_text()


def test_dry_run_changes_nothing(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    before = note.read_text()
    zot = FakeZotero()
    result = add_ticked(cfg, conn, [], [], lambda: writer(zot, _keychain), FakeCrossref(), TODAY, dry_run=True)
    assert result.waiting == 1 and zot.created == [] and note.read_text() == before


def test_dry_run_counts_a_repeat_tick_as_the_real_run_would(tmp_path):
    # A paper ticked in two notes: the real run adds it once and marks the second tick already in Zotero.
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    _note(cfg, "2026-11-22 Discovery.md", [_line(cid)])
    _note(cfg, "2026-11-29 Discovery.md", [_line(cid)])
    zot = FakeZotero()
    dry = add_ticked(cfg, conn, [], [], lambda: writer(zot, _keychain), FakeCrossref(), TODAY, dry_run=True)
    assert zot.created == []
    real = add_ticked(cfg, conn, [], [], lambda: writer(zot, _keychain), FakeCrossref(), TODAY)
    assert len(real.added) == 1 and real.already == 1
    assert (dry.waiting, dry.already) == (1, 1), dry.line()


def test_no_doi_paper_links_its_arxiv_page_and_a_chapter_keeps_its_doi_in_extra(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    arx = upsert(conn, Candidate("An arXiv paper", arxiv_id="2401.00001", is_preprint=True, venue="arXiv",
                                 authors=({"family": "Lee", "given": "A"},)), "keyword", "q", "r", NOW)
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (arx,)).fetchone()
    got = zotero_item(row, {}, "COL")
    assert got["itemType"] == "preprint" and got["url"] == "https://arxiv.org/abs/2401.00001"
    assert got["archiveID"] == "arXiv:2401.00001" and got["repository"] == "arXiv"
    assert got["creators"] == [{"creatorType": "author", "lastName": "Lee", "firstName": "A"}]
    ch = upsert(conn, Candidate("A chapter", doi="10.9/ch", work_type="book-chapter", venue="A book",
                                authors=({"family": "Roe"},)), "journal", "d", "r", NOW)
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (ch,)).fetchone()
    got = zotero_item(row, {"volume": "2", "issue": "1", "ISSN": "x"}, "COL")
    assert got["itemType"] == "bookSection" and got["bookTitle"] == "A book" and got["extra"] == "DOI: 10.9/ch"
    assert "issue" not in got and "ISSN" not in got and got["volume"] == "2"


def test_added_papers_waiting_for_a_pdf_and_the_save_label(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    conn.execute("INSERT INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?,?,?,?,?)",
                 (cid, "2026-11-22", "read", "10.9/p", "n.md"))
    _note(cfg, "2026-11-22 Discovery.md", [_line(cid)])
    _run(cfg, conn, FakeZotero())
    assert waiting_for_pdf(conn, []) == ["Paper"]
    saved = dict(item("Paper", doi="10.9/p", pdf=False), item_key="NEW2")
    assert waiting_for_pdf(conn, [saved]) == ["Paper"]
    assert waiting_for_pdf(conn, [dict(item("Paper", doi="10.9/p"), item_key="NEW2")]) == []
    lines = pdf_lines(["Paper"], "zotwise discovery")
    assert lines[0] == "## Added from your ticks, waiting for a PDF" and "Find Available PDFs" in lines[-2]
    # The next inventory holds it: the labels sync counts it as a save, by its DOI.
    sync_labels(conn, [saved], NOW)
    assert labels(conn)[cid][0] == "pos"


def test_ensure_zotero_opens_it_once_and_waits(tmp_path):
    zot = FakeZotero(answering=False)
    opened, slept = [], []

    def opener():
        opened.append(1)
        zot.answering = True
    deps = Deps(send=zot, opener=opener, sleep=slept.append)
    assert ensure_zotero(deps, None) and opened == [1] and slept == [10]
    never = Deps(send=FakeZotero(answering=False), opener=lambda: None, sleep=lambda s: None)
    assert not ensure_zotero(never, None)


def test_writer_needs_a_key(tmp_path):
    def no_key(args, **kw):
        class Done:
            returncode, stdout = 44, ""
        return Done()
    try:
        writer(FakeZotero(), no_key)
    except Exception as exc:          # noqa: BLE001 (the message is what is checked)
        assert "zotwise zotero authorize" in str(exc)
    else:
        raise AssertionError("a writer without a key")
    assert isinstance(writer(FakeZotero(), _keychain), LocalWriter)


# The command: `zotwise discovery add-ticked [--dry-run]`, and `zotwise zotero authorize`.

def _main(cfg, monkeypatch, argv, deps):
    import contextlib
    import io
    from zotwise.discovery import command, sunday
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(command, "add_deps", lambda: deps)
    monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: [])
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err):
        code = command.discovery_main(argv, out)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def test_add_ticked_command_dry_run_reads_the_snapshot_and_writes_nothing(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    zot = FakeZotero(answering=False)          # never asked
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--dry-run"], Deps(send=zot, runner=_keychain,
                                                                           crossref=FakeCrossref()))
    assert code == 0 and "would add: Paper" in text and "Ticked papers: 1 to add, 0 already in Zotero" in text
    assert "added to Zotero" not in text and "waiting" not in text
    assert "added to Zotero," not in note.read_text()


def test_add_ticked_command_adds_and_reports(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    conn.close()
    zot = FakeZotero()
    code, text = _main(cfg, monkeypatch, ["add-ticked"], Deps(send=zot, runner=_keychain, crossref=FakeCrossref(),
                                                              today=lambda: TODAY))
    assert code == 0 and "Ticked papers: 1 added to Zotero, 0 already in Zotero" in text
    assert "added to Zotero, 2026-12-13" in note.read_text()


def test_add_ticked_command_waits_when_zotero_stays_closed(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    deps = Deps(send=FakeZotero(answering=False), opener=lambda: None, sleep=lambda s: None)
    code, text = _main(cfg, monkeypatch, ["add-ticked"], deps)
    assert code == 2 and "the ticks wait" in text


def _held(cfg, name="library.lock"):
    # This process is alive, so its lock counts as held.
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.data_dir / name
    path.write_text(f"pid {os.getpid()} discovery backlog triage X\n")
    return path


def _ticked(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    conn.close()
    return cfg, note


def _deps(sleep):
    return Deps(send=FakeZotero(), runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY, sleep=sleep)


def test_with_lock_wait_a_lock_freed_during_the_wait_lets_the_ticks_be_added(tmp_path, monkeypatch):
    cfg, note = _ticked(tmp_path)
    lock, slept = _held(cfg), []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            lock.unlink()
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--lock-wait", "30"], _deps(sleep))
    assert code == 0 and slept == [60, 60, 60], text
    assert "Ticked papers: 1 added to Zotero" in text and "added to Zotero, 2026-12-13" in note.read_text()


def test_lock_wait_is_one_budget_for_both_locks(tmp_path, monkeypatch):
    # The library lock is freed after 20 minutes; the discovery lock, held all along, gets the 10 left.
    cfg, note = _ticked(tmp_path)
    library, slept = _held(cfg), []
    _held(cfg, "discovery.lock")

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 20:
            library.unlink()
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--lock-wait", "30"], _deps(sleep))
    assert code == 5 and slept == [60] * 30, (code, len(slept), text)
    assert "added to Zotero," not in note.read_text()
    assert not library.exists()                 # its own library lock is let go


def test_typed_by_hand_a_held_lock_stops_add_ticked_at_once(tmp_path, monkeypatch):
    cfg, note = _ticked(tmp_path)
    _held(cfg)
    slept = []
    code, _ = _main(cfg, monkeypatch, ["add-ticked"], _deps(slept.append))
    assert code == 5 and slept == [] and "added to Zotero," not in note.read_text()


def test_authorize_stores_a_lasting_key_and_never_prints_it(capsys):
    from zotwise.zotero.command import run_authorize
    stored = []

    def send(method, url, headers, body, timeout):
        if method == "GET":
            return 200, {"Zotero-Server-ID": SID}, "{}"
        assert url.endswith("/api/local/authorize") and json.loads(body) == {"appName": "zotwise"}
        return 200, {}, json.dumps({"key": "SECRETKEY", "remember": True})

    def runner(args, **kw):
        stored.append((args, kw.get("input")))

        class Done:
            returncode, stdout = 0, "SECRETKEY\n"
        return Done()
    assert run_authorize(send, runner) == 0
    assert stored[0][0] == ["security", "-i"]
    assert stored[0][1].startswith("add-generic-password -U -s zotwise-zotero-local -a zotwise -w ")
    assert "SECRETKEY" not in capsys.readouterr().out


def test_authorize_with_a_one_time_allow_stores_nothing():
    from zotwise.zotero.command import run_authorize

    def send(method, url, headers, body, timeout):
        if method == "GET":
            return 200, {"Zotero-Server-ID": SID}, "{}"
        return 200, {}, json.dumps({"key": "K", "remember": False})
    stored = []
    assert run_authorize(send, lambda args, **kw: stored.append(args)) == 1 and stored == []


def test_status_counts_held_ticked_reference_and_bare_candidates(tmp_path):
    from zotwise.control.status import discovery as status_discovery
    cfg = replace(config(tmp_path), discovery_reference_collections=("Learning",))
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    add(conn, "No identifier", doi=None)
    conn.execute("INSERT INTO held_for_explore (cand_id) VALUES (?)", (cid,))
    conn.execute("INSERT INTO zotero_adds (cand_id, item_key, outcome, added_at, note_file) VALUES "
                 "(?, 'K', 'added', '2026-12-13', 'n.md')", (cid,))
    conn.commit()
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({
        "collections": [{"key": "L", "name": "Learning", "parent_key": None}],
        "items": [dict(item("A"), collections=["L"]), item("B")]}))
    got = status_discovery(cfg)
    assert {k: got[k] for k in ("held_out_of_weekly", "no_identifier", "ticked_added", "ticked_already",
                                "reference_papers", "add_collection")} == {
        "held_out_of_weekly": 1, "no_identifier": 1, "ticked_added": 1, "ticked_already": 0, "reference_papers": 1,
        "add_collection": "zotwise discovery"}


# Review fixes: the key never goes through a proxy or onto a command line; the dry run never writes the store;
# a mark follows its paper's tag; each add is committed as it is made.

def test_local_writes_never_use_a_proxy_or_follow_a_redirect(monkeypatch):
    import socket
    import urllib.request
    from zotwise.zotero import localwrite
    # A proxy from the environment would receive the key: the request must still go straight to the port.
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:1")
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:1")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(localwrite.ZoteroNotAnswering) as exc:
        localwrite.urllib_send("GET", f"http://127.0.0.1:{port}/api/", {}, None, 2)
    assert "proxy.invalid" not in str(exc.value) and "refused" in str(exc.value).lower()
    redirects = [h for h in localwrite.OPENER.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert redirects and all(type(h) is not urllib.request.HTTPRedirectHandler for h in redirects)


def test_authorize_keeps_the_key_off_the_command_line():
    from zotwise.zotero.command import run_authorize
    calls = []

    def send(method, url, headers, body, timeout):
        if method == "GET":
            return 200, {"Zotero-Server-ID": SID}, "{}"
        return 200, {}, json.dumps({"key": "SECRETKEY", "remember": True})

    def runner(args, **kw):
        calls.append((args, kw.get("input")))

        class Done:
            returncode, stdout = 0, "SECRETKEY\n"
        return Done()
    assert run_authorize(send, runner) == 0
    assert all("SECRETKEY" not in " ".join(args) for args, _ in calls)
    assert any(stdin and "SECRETKEY" in stdin for _, stdin in calls)


def test_dry_run_command_leaves_an_old_store_untouched(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    conn.execute("DROP TABLE zotero_adds")
    conn.execute("PRAGMA user_version = 12")
    conn.commit()
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    from zotwise.discovery.store import store_path
    before = store_path(cfg.data_dir).read_bytes()
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--dry-run"], Deps(send=FakeZotero(), runner=_keychain,
                                                                           crossref=FakeCrossref()))
    assert code == 0 and "would add: Paper" in text
    assert store_path(cfg.data_dir).read_bytes() == before


def test_a_mark_follows_its_paper_when_the_note_changed(tmp_path):
    from zotwise.discovery.adds.ticks import added_mark, mark_lines, read_ticks
    cfg = config(tmp_path)
    note = _note(cfg, "2026-11-22 Discovery.md", ["- [x] **A** <!-- cand_id: 1 -->", "- [x] **B** <!-- cand_id: 2 -->"])
    (tick_a, _tick_b) = read_ticks(note.parent)
    # Edited while Zotero was asked: a line above, so A's line index now holds nothing of A's.
    note.write_text(note.read_text().replace("## Read\n", "## Read\n\nA new line.\n"))
    mark_lines([(tick_a, added_mark("2026-12-13"))])
    text = note.read_text()
    assert "**A** <!-- cand_id: 1 --> added to Zotero" in text and "cand_id: 2 --> added" not in text


def test_each_add_is_committed_as_it_is_made(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "One", doi="10.9/a"), "One", "x", "10.9/a"),
                                           _line(add(conn, "Two", doi="10.9/b"), "Two", "x", "10.9/b")])
    zot = FakeZotero()
    real = zot.__call__
    seen = []

    def flaky(method, url, headers, body, timeout):
        if method == "POST" and url.endswith("/items") and seen:
            raise RuntimeError("killed mid-run")
        got = real(method, url, headers, body, timeout)
        if method == "POST" and url.endswith("/items"):
            seen.append(1)
        return got
    try:
        _run(cfg, conn, flaky)
    except RuntimeError:
        pass
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM zotero_adds").fetchone()[0] == 1


def test_a_non_json_answer_leaves_the_tick_waiting(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])

    def garbled(method, url, headers, body, timeout):
        if method == "GET":
            return 200, {"Zotero-Server-ID": SID}, "{}"
        return 200, {}, "<html>not json</html>"
    result = _run(cfg, conn, garbled)
    assert result.waiting == 1 and result.added == []


def _reading_list(cfg, conn):
    from zotwise.discovery.ticks import TABLE as TICK_TABLES
    conn.executescript(TICK_TABLES)
    read, seen, there = add(conn, "Read me", doi="10.9/r"), add(conn, "Seen only", doi="10.9/s"), \
        add(conn, "Have it", doi="10.9/h")
    conn.executemany("INSERT INTO reading_ticks (cand_id, list, read, imported_at) VALUES (?, 'close-2026-12', ?, 't')",
                     [(read, 1), (seen, 0), (there, 1)])
    conn.commit()
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    have = [{"item_key": "H1", "doi": "10.9/h", "title": "Have it"}]
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": have, "collections": []}))
    return have


def test_add_ticked_list_counts_asks_and_skips_papers_in_zotero(tmp_path, monkeypatch):
    from zotwise.discovery import sunday
    cfg = config(tmp_path)
    have = _reading_list(cfg, store(cfg))
    zot = FakeZotero()
    asked = []
    deps = Deps(send=zot, runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY,
                ask=lambda q: asked.append(q) or False)
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--list", "close-2026-12"], deps)
    assert code == 0 and asked and "Nothing added" in text and zot.created == []
    assert "Reading list close-2026-12: 2 papers ticked" in text
    # The count before the question says what would be added, not that anything waits.
    assert "Ticked papers: 1 to add, 1 already in Zotero" in text and "waiting" not in text
    monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: have)
    import io
    from zotwise.discovery import command
    out = io.StringIO()
    assert command.discovery_main(["add-ticked", "--list", "close-2026-12", "--yes"], out) == 0, out.getvalue()
    assert [r["title"] for t, r in zot.created if t == "items"] == ["Read me"]
    assert "Ticked papers: 1 added to Zotero, 1 already in Zotero" in out.getvalue()


def test_add_ticked_list_with_nothing_to_add_asks_nothing(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    from zotwise.discovery.ticks import TABLE as TICK_TABLES
    conn.executescript(TICK_TABLES)
    there = add(conn, "Have it", doi="10.9/h")
    conn.execute("INSERT INTO reading_ticks (cand_id, list, read, imported_at) VALUES (?, 'close-2026-12', 1, 't')",
                 (there,))
    conn.commit()
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    have = [{"item_key": "H1", "doi": "10.9/h", "title": "Have it"}]
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": have, "collections": []}))
    zot = FakeZotero(answering=False)          # never asked: nothing to add
    asked = []
    deps = Deps(send=zot, runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY,
                ask=lambda q: asked.append(q) or True)
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--list", "close-2026-12"], deps)
    assert code == 0 and not asked and zot.created == []
    assert "1 already in Zotero" in text and "Nothing to add" in text


def _unstable(monkeypatch, cfg, tmp_path):
    """A config that reads Zotero, whose library moves under every read."""
    from dataclasses import replace
    from zotwise.discovery import sunday
    from zotwise.zotero.api import InventoryUnstable

    def moving(*a, **k):
        raise InventoryUnstable("the library changed while it was read")
    monkeypatch.setattr(sunday, "build_inventory", moving)
    return replace(cfg, zotero_api="http://127.0.0.1:23119/api", zotero_data_dir=tmp_path)


def test_an_unstable_library_read_in_add_ticked_exits_1_not_unreachable(tmp_path, monkeypatch, capsys):
    # Zotero answered, so this is an error (1), not "Zotero unreachable" (2).
    import io
    from zotwise.discovery import command
    cfg = _unstable(monkeypatch, config(tmp_path), tmp_path)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(command, "add_deps", lambda: Deps(send=FakeZotero(), runner=_keychain))
    out = io.StringIO()
    assert command.discovery_main(["add-ticked"], out) == 1, out.getvalue()
    assert "library changed while it was read" in capsys.readouterr().err


def test_an_unstable_library_read_in_discovery_run_exits_1(tmp_path, monkeypatch, capsys):
    import io
    from zotwise.discovery import command
    cfg = _unstable(monkeypatch, config(tmp_path), tmp_path)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(command, "_run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    out = io.StringIO()
    assert command.discovery_main(["run", "--scheduled"], out) == 1, out.getvalue()
    assert "library changed while it was read" in capsys.readouterr().err


def test_authorize_exits_2_when_zotero_does_not_answer():
    from zotwise.zotero.command import run_authorize
    from zotwise.zotero.localwrite import ZoteroNotAnswering

    def send(method, url, headers, body, timeout):
        raise ZoteroNotAnswering("Zotero's local API does not answer (refused)")
    assert run_authorize(send, lambda *a, **k: None) == 2


# Every Zotero write goes to the host and port of zotero_api, as every read does, and only on this machine.

def test_local_writes_go_to_the_host_and_port_of_zotero_api():
    from zotwise.zotero.localwrite import LOCAL_ROOT, LocalWriteError, local_root
    assert local_root("http://localhost:23120/api/users/0") == "http://localhost:23120/api/"
    assert local_root("http://127.0.0.1:23119/api") == "http://127.0.0.1:23119/api/"
    assert local_root(None) == LOCAL_ROOT
    # Off this machine the key would leave it: no write is tried at all.
    with pytest.raises(LocalWriteError):
        local_root("http://zotero.example.org:23119/api/users/0")


def test_add_ticked_writes_on_the_configured_port(tmp_path, monkeypatch):
    cfg = replace(config(tmp_path), zotero_api="http://localhost:23120/api/users/0")
    conn = store(cfg)
    _note(cfg, "2026-11-22 Discovery.md", [_line(add(conn, "Paper", doi="10.9/p"))])
    conn.close()
    zot, urls = FakeZotero(), []

    def send(method, url, headers, body, timeout):
        urls.append(url)
        return zot(method, url, headers, body, timeout)
    code, _ = _main(cfg, monkeypatch, ["add-ticked"], Deps(send=send, runner=_keychain, crossref=FakeCrossref(),
                                                           today=lambda: TODAY))
    assert code == 0 and zot.created and urls
    assert all(u.startswith("http://localhost:23120/api/") for u in urls)


def test_authorize_asks_the_configured_port():
    from zotwise.zotero.command import run_authorize
    urls = []

    def send(method, url, headers, body, timeout):
        urls.append(url)
        if method == "GET":
            return 200, {"Zotero-Server-ID": SID}, "{}"
        return 200, {}, json.dumps({"key": "K", "remember": False})
    assert run_authorize(send, lambda *a, **k: None, "http://localhost:23120/api/users/0") == 1
    assert urls and all(u.startswith("http://localhost:23120/api/") for u in urls)


def test_the_crossref_lookup_quotes_the_doi_but_keeps_its_slash():
    from zotwise.discovery.adds.item import crossref_extra
    cr = FakeCrossref()
    crossref_extra(cr, "10.1002/(sici)1097-0258(19980430)17:8<857::aid-sim777>3.0.co;2-e")
    assert cr.asked == ["https://api.crossref.org/works/10.1002/%28sici%291097-0258%2819980430%2917%3A8%3C857%3A%3A"
                        "aid-sim777%3E3.0.co%3B2-e"]
    crossref_extra(cr, "10.9/a#b?c")
    assert cr.asked[-1] == "https://api.crossref.org/works/10.9/a%23b%3Fc"
