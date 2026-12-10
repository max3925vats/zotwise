"""The backlog calibration note and its tick labels."""

from datetime import datetime, timezone

from zotwise.discovery.backlog.calibrate import calibrate, draw, newest_note, tick_labels
from zotwise.discovery.store import open_store, store_path

from test_discovery_backlog_triage import _seed
from triage_fakes import VERSION, make_config

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)


def test_the_draw_spreads_over_the_deciles_and_is_stable(tmp_path):
    cfg = make_config(tmp_path)
    ids = _seed(cfg, 500)
    conn = open_store(store_path(cfg.data_dir))
    picked = draw(conn, VERSION, 7)
    assert len(picked) == 100 and picked == draw(conn, VERSION, 7) and picked != draw(conn, VERSION, 8)
    rank = {c: i for i, c in enumerate(ids)}            # ids are best score first
    assert [sum(1 for c in picked if d * 50 <= rank[c] < (d + 1) * 50) for d in range(10)] == [10] * 10


def test_calibrate_writes_once_and_does_not_draw_again(tmp_path):
    cfg = make_config(tmp_path)
    _seed(cfg, 300)
    conn = open_store(store_path(cfg.data_dir))
    first = calibrate(conn, cfg, NOW)
    assert first.drawn_now and first.count == 100
    assert first.path == cfg.vault_root / cfg.discovery_dir / "Backlog" / "Calibration 2026-11-25.md"
    text = first.path.read_text()
    assert text.startswith("---\ntype: discovery-backlog-calibration\n")
    assert text.count("- [ ] close <!-- cand_id: ") == 100 and text.count("- [ ] not <!-- cand_id: ") == 100
    assert "https://doi.org/10.9/b" in text
    again = calibrate(conn, cfg, datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert not again.drawn_now and again.path == first.path and "nothing drawn again" in again.message
    first.path.unlink()
    assert calibrate(conn, cfg, NOW).path.read_text() == text
    assert newest_note(cfg) == first.path


def test_ticks_become_labels_by_kind_and_weight(tmp_path):
    cfg = make_config(tmp_path)
    _seed(cfg, 200)
    conn = open_store(store_path(cfg.data_dir))
    res = calibrate(conn, cfg, NOW)
    lines = res.path.read_text().splitlines()
    boxes = [i for i, x in enumerate(lines) if "<!-- cand_id: " in x]
    cid = lambda i: int(lines[i].split("cand_id: ")[1].split()[0])     # noqa: E731
    # Paper 1: close; paper 2: not; paper 3: adjacent and not (doubled); paper 4: close, already a positive.
    for i in (boxes[0], boxes[5], boxes[7], boxes[8], boxes[9]):
        lines[i] = lines[i].replace("[ ]", "[x]")
    lines[boxes[0]] += " ✅ 2026-11-26"               # the Tasks plugin's done date after the comment
    res.path.write_text("\n".join(lines))
    already = cid(boxes[9])
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1, 'zotero_save', 't')",
                 (already,))
    conn.commit()
    got = tick_labels(conn, cfg, NOW)
    assert (got.positive, got.negative, got.kept, got.doubled) == (1, 1, 1, [cid(boxes[6])])
    labels = {int(r[0]): tuple(r[1:]) for r in conn.execute("SELECT cand_id, label, weight, source FROM labels")}
    assert labels[cid(boxes[0])] == ("pos", 1.0, "tick") and labels[cid(boxes[5])] == ("neg", 1.0, "tick")
    assert labels[already] == ("pos", 1.0, "zotero_save")
    assert "ticked more than once, skipped: 1" in "\n".join(got.lines())
