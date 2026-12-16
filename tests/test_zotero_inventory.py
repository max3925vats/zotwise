"""Zotero inventory contract: Zotero is only read, the library lock is held while inventory.json is written, paged,
every attachment checked.

No live API: a fake fetch serves tests/fixtures/zotero/library.json page by page.
"""

import hashlib
import io
import json
import socket
import urllib.parse
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.zotero import api
from zotwise.zotero.command import EXIT_UNREACHABLE, run_inventory
from zotwise.zotero.inventory import normalize_doi

FIXTURE = Path(__file__).parent / "fixtures" / "zotero" / "library.json"
CLEAN_A = b"%PDF-1.4\nA\n%%EOF\n"
CLEAN_B = b"%PDF-1.7\nB\n%%EOF\n"
CLEAN_L = b"%PDF-1.5\nlinked\n%%EOF\n"
WRAPPED = (b"--BOUND\r\nContent-Disposition: form-data; name=\"file\"; filename=\"w.pdf\"\r\n\r\n"
           + CLEAN_A + b"\r\n--BOUND--\r\n")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class FakeApi:
    """Serves the fixture lists with start/limit paging and records every URL asked for."""

    def __init__(self, storage: Path, linked: Path):
        raw = FIXTURE.read_text().replace("{STORAGE}", str(storage)).replace("{LINKED}", str(linked))
        self.lib = json.loads(raw)
        self.urls = []

    def __call__(self, url: str):
        self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.path.endswith("/collections"):
            records = self.lib["collections"]
        else:
            records = self.lib["attachments"] if q.get("itemType") == "attachment" else self.lib["top"]
        start, limit = int(q["start"]), int(q["limit"])
        headers = {"Last-Modified-Version": str(self.lib["last_modified_version"]),
                   "Total-Results": str(len(records))}
        return headers, records[start:start + limit]


@pytest.fixture()
def env(tmp_path: Path):
    return make_env(tmp_path)


def make_env(tmp_path: Path) -> dict:
    """The fixture library on disk and its fake API; shared with tests/test_zotero_audit.py."""
    zdir = tmp_path / "Zotero"
    storage = zdir / "storage"
    for key, name, data in [("PDFA0001", "a one.pdf", CLEAN_A), ("PDFA0002", "a2.pdf", CLEAN_B),
                            ("WRAPC001", "w.pdf", WRAPPED), ("DUPC0001", "copy.pdf", CLEAN_A)]:
        (storage / key).mkdir(parents=True)
        (storage / key / name).write_bytes(data)
    linked = tmp_path / "elsewhere" / "linked.pdf"
    linked.parent.mkdir()
    linked.write_bytes(CLEAN_L)

    data_dir = tmp_path / "data"
    cfg = Config(vault_root=tmp_path / "vault", data_dir=data_dir,
                 zotero_api="http://localhost:23119/api/users/0", zotero_data_dir=zdir)
    return {"cfg": cfg, "fake": FakeApi(storage, linked), "storage": storage,
            "linked": linked, "data_dir": data_dir}


def _run(env):
    out = io.StringIO()
    code = run_inventory(env["cfg"], fetch=env["fake"], page_size=2, out=out)
    zout = env["data_dir"] / "zotero"
    inv = json.loads((zout / "inventory.json").read_text())
    assert sorted(p.name for p in zout.iterdir()) == ["inventory.json"]    # lab_match.json retired
    return code, out.getvalue(), inv


def _att(inv, key):
    return next(a for i in inv["items"] for a in i["attachments"] if a["attachment_key"] == key)


def test_pages_through_everything(env):
    code, _, inv = _run(env)
    assert code == 0
    # 4 top records at 2 per page, 7 attachments at 2 per page, 3 collections at 2 per page.
    starts = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["start"][0] for u in env["fake"].urls]
    assert starts == ["0", "2", "0", "2", "4", "6", "0", "2"]
    assert [i["item_key"] for i in inv["items"]] == ["ITEMAAAA", "ITEMBBBB", "ITEMCCCC"]   # note skipped
    assert inv["library_version"] == 39 and inv["library_versions_seen"] == [39]


def test_fetch_all_stops_on_short_page_without_total():
    pages = {0: [1, 2], 2: [3]}

    def fetch(url):
        return {}, pages[int(url.rsplit("start=", 1)[1])]

    records, _ = api.fetch_all(fetch, "http://x", "items/top", page_size=2)
    assert records == [1, 2, 3]


def test_item_with_two_pdfs_and_metadata(env):
    _, _, inv = _run(env)
    item = next(i for i in inv["items"] if i["item_key"] == "ITEMAAAA")
    assert [a["attachment_key"] for a in item["attachments"]] == ["PDFA0001", "PDFA0002"]
    assert item["first_author"]["last"] == "Halvard"       # editor listed first is skipped
    assert item["year"] == 2016 and item["doi"] == "10.5555/jipc.2016.00901"
    a = _att(inv, "PDFA0001")
    assert a["path_source"] == "links.enclosure" and a["path"].endswith("PDFA0001/a one.pdf")
    assert a["exists"] and a["sha256"] == sha(CLEAN_A) and a["size"] == len(CLEAN_A)
    assert a["starts_with_pdf"] is True and a["mime_wrapped"] is False


def test_ingest_fields_and_collection_tree(env):
    # The inventory keeps tags, date added, collection keys, venue fields,
    # creators with first and last names, the raw date, and the collection tree.
    _, _, inv = _run(env)
    a = next(i for i in inv["items"] if i["item_key"] == "ITEMAAAA")
    assert a["tags"] == ["extract", "mm"] and a["date_added"] == "2026-05-01T20:00:00Z"
    assert a["collections"] == ["COLLCHLD"] and a["date"] == "2016-11-02"
    assert a["publication_title"] == "Journal of Invented Separation Science"
    assert a["book_title"] is None and a["institution"] is None
    assert a["creators"][1] == {"type": "author", "name": "Halvard, Imogen",
                                "first": "Imogen", "last": "Halvard"}
    book = next(i for i in inv["items"] if i["item_key"] == "ITEMBBBB")
    assert book["creators"] == [{"type": "author", "name": "Some Consortium", "first": "", "last": "Some Consortium"}]


def test_abstract_recorded_from_abstract_note(env):
    # Kept as Zotero has it; none or empty is None.
    _, _, inv = _run(env)
    by_key = {i["item_key"]: i for i in inv["items"]}
    assert by_key["ITEMAAAA"]["abstract"] == "Additive one and additive two weaken  protein-ligand binding\n" \
                                              "on mixed-mode resins."
    assert by_key["ITEMBBBB"]["abstract"] is None      # no abstractNote field at all
    assert by_key["ITEMCCCC"]["abstract"] is None      # an empty abstractNote
    c = next(i for i in inv["items"] if i["item_key"] == "ITEMCCCC")
    assert c["collections"] == ["COLLCHLD", "COLLROOT"]
    # The trashed collection is dropped; a top-level collection has no parent key.
    assert inv["collections"] == [
        {"key": "COLLCHLD", "name": "Mixed Mode", "parent_key": "COLLROOT"},
        {"key": "COLLROOT", "name": "Separations", "parent_key": None},
    ]


def test_linked_file_and_link(env):
    _, _, inv = _run(env)
    linked = _att(inv, "LINKB001")
    assert linked["path_source"] == "data.path" and linked["path"] == str(env["linked"])
    assert linked["exists"] and linked["sha256"] == sha(CLEAN_L)
    url = _att(inv, "URLB0001")
    assert url["path"] is None and url["exists"] is None and url["sha256"] is None
    book = next(i for i in inv["items"] if i["item_key"] == "ITEMBBBB")
    assert book["doi"] == "10.5555/book.1" and book["doi_source"] == "extra"


def test_missing_and_wrapped_files(env):
    _, text, inv = _run(env)
    missing = _att(inv, "MISSC001")
    assert missing["path_source"] == "storage/<key>/<filename>" and missing["exists"] is False
    wrapped = _att(inv, "WRAPC001")
    assert wrapped["starts_with_pdf"] is False and wrapped["mime_wrapped"] is True
    assert "missing on disk: 1 (MISSC001)" in text
    assert "MIME-wrapped: 1 (WRAPC001)" in text


def test_storage_left_untouched(env):
    before = {p: p.read_bytes() for p in env["storage"].rglob("*") if p.is_file()}
    _run(env)
    after = {p: p.read_bytes() for p in env["storage"].rglob("*") if p.is_file()}
    assert before == after


def test_duplicates(env):
    _, text, _ = _run(env)
    assert f"{sha(CLEAN_A)[:12]}: ITEMAAAA, ITEMCCCC" in text
    assert "10.5555/jipc.2016.00901: ITEMAAAA, ITEMCCCC" in text


def test_unreachable_writes_nothing(env):
    def refuse(url):
        raise api.ZoteroUnreachable("no answer")
    out = io.StringIO()
    code = run_inventory(env["cfg"], fetch=refuse, out=out)
    assert code == EXIT_UNREACHABLE == 2
    assert not (env["data_dir"] / "zotero").exists()
    assert len(out.getvalue().strip().splitlines()) == 2 and "Zotero local API unreachable" in out.getvalue()


def test_http_fetch_refused_port_is_unreachable():
    with socket.socket() as s:            # grab a free port, then close it so nothing listens
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(api.ZoteroUnreachable):
        api.http_fetch(f"http://127.0.0.1:{port}/api/users/0/items/top")


def test_normalizers():
    assert normalize_doi(" https://doi.org/10.1/ABC ") == "10.1/abc"


def test_a_hash_is_reused_only_while_the_attachments_zotero_version_is_unchanged(tmp_path, monkeypatch):
    from zotwise.zotero import files
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(CLEAN_A)
    first = files.check_file(str(pdf), True, None, 3)
    hashed = []
    real = files._hash
    monkeypatch.setattr(files, "_hash", lambda path: hashed.append(path) or real(path))
    # Same Zotero version, size and modification time: the stored hash stands, the file is not read again.
    again = files.check_file(str(pdf), True, {**first, "zotero_version": 3}, 3)
    assert again["sha256"] == first["sha256"] and hashed == []
    # The attachment's version moved (Zotero saw a change, even one that kept size and mtime): hashed again.
    moved = files.check_file(str(pdf), True, {**first, "zotero_version": 3}, 4)
    assert moved["sha256"] == first["sha256"] and hashed == [str(pdf)]
