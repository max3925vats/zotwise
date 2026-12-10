"""Backfill notes by hub."""

import io
from datetime import date, datetime, timezone

from zotwise.discovery import command
from zotwise.discovery.backlog.notes import write_backlog_notes
from zotwise.discovery.labels import BACKFILL, VERDICT_SECTIONS
from zotwise.discovery.pastnotes import update_past_notes
from zotwise.discovery.store import open_store, store_path

from test_discovery_backfill_triage import _run, _seed
from test_discovery_backlog_triage import _seed as alert_seed
from test_discovery_backlog_triage import env  # noqa: F401  (the fixture)
from triage_fakes import HUBS, FakeTriage, verdict_line

NOW = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)


def _writer(calls):
    """calls: cand_id -> (verdict, hubs)."""
    def write(records):
        return "".join(verdict_line(r, *calls.get(r["cand_id"], ("not", ())), reason="fits the hub") + "\n"
                       for r in records)
    return write


def _years(cfg, years):
    conn = open_store(store_path(cfg.data_dir))
    for cid, year in years.items():
        conn.execute("UPDATE candidates SET year = ? WHERE cand_id = ?", (year, cid))
    conn.commit()
    conn.close()


def test_folder_grouping_by_publication_year_and_shown(env):  # noqa: F811
    ids = _seed(env, 5, months=("2023-06", "2024-03"))
    _years(env, {ids[0]: 2023, ids[1]: 2024, ids[2]: None, ids[3]: 2024})
    hic, ads = HUBS[0][0], HUBS[1][0]
    calls = {ids[0]: ("close", (hic,)), ids[1]: ("adjacent", (hic, ads)), ids[2]: ("close", (hic,)),
             ids[3]: ("close", ())}
    code, text, _ = _run(["--route", "subscription"], FakeTriage(write=_writer(calls)))
    assert code == 0, text
    assert "Backfill notes: 4 new items in 2 notes" in text
    folder = env.vault_root / env.discovery_dir / "Backfill"
    note = (folder / f"{hic}.md").read_text()
    assert note.startswith("---\ntype: discovery-backfill\n") and f"# Backfill: {hic}" in note
    assert note.index("## 2024") < note.index("## 2023") < note.index("## Unknown year")
    assert "Found by: journal." in note and "scholar_alert" not in note and "[ ]" not in note
    assert f"<!-- cand_id: {ids[3]} -->" in (folder / "Other.md").read_text()
    assert not (env.vault_root / env.discovery_dir / "Backlog").exists()
    conn = open_store(store_path(env.data_dir))
    shown = {int(r[0]): (r[1], r[2]) for r in conn.execute("SELECT cand_id, section, note_file FROM shown")}
    assert set(shown) == {ids[0], ids[1], ids[2], ids[3]}
    assert shown[ids[0]] == ("backfill", f"{env.discovery_dir}/Backfill/{hic}.md")
    assert BACKFILL in VERDICT_SECTIONS
    assert write_backlog_notes(env, conn, NOW, "backfill") == ""        # no duplicates across runs
    assert note == (folder / f"{hic}.md").read_text()


def test_no_item_in_both_note_sets(env):  # noqa: F811
    hic = HUBS[0][0]
    alerts = alert_seed(env, 2, months=("2024-03-10",))
    fills = _seed(env, 2, months=("2024-03",), start=100)
    every = {cid: ("close", (hic,)) for cid in alerts + fills}
    _run(["--route", "subscription"], FakeTriage(write=_writer(every)))
    out = io.StringIO()
    command.discovery_main(["backlog", "triage", "--route", "subscription"], out,
                           extractor=FakeTriage(write=_writer(every)))
    backlog = (env.vault_root / env.discovery_dir / "Backlog" / f"{hic}.md").read_text()
    backfill = (env.vault_root / env.discovery_dir / "Backfill" / f"{hic}.md").read_text()
    assert all(f"cand_id: {c} " in backfill and f"cand_id: {c} " not in backlog for c in fills)
    assert all(f"cand_id: {c} " in backlog and f"cand_id: {c} " not in backfill for c in alerts)


def test_a_saved_paper_moves_in_a_backfill_note_and_the_command(env):  # noqa: F811
    ids = _seed(env, 3, months=("2024-03",))
    hic = HUBS[0][0]
    _run(["--route", "subscription"], FakeTriage(write=_writer({ids[0]: ("close", (hic,))})))
    conn = open_store(store_path(env.data_dir))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1, 'zotero_save', 't')",
                 (ids[0],))
    conn.commit()
    stats = update_past_notes(conn, env.vault_root, {"10.8/f0": date(2026, 11, 30)}, date(2026, 12, 1))
    assert stats.moved == 1
    path = env.vault_root / env.discovery_dir / "Backfill" / f"{hic}.md"
    assert "## Added to library" in path.read_text() and "(added 2026-11-30)" in path.read_text()
    conn.execute("UPDATE triage SET verdict = 'close', hubs = ? WHERE cand_id = ?", (f'["{hic}"]', ids[2]))
    conn.commit()
    conn.close()
    out = io.StringIO()
    assert command.discovery_main(["backfill", "notes"], out) == 0
    assert "Backfill notes: 1 new items in 1 notes" in out.getvalue()
    text = path.read_text()
    assert text.index(f"cand_id: {ids[2]} ") < text.index("## Added to library") < text.index(f"cand_id: {ids[0]} ")
