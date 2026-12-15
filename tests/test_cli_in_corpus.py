"""Which render target is the library's corpus (held-out papers apply) and which is a comparison render, however
the data folder is reached: a symlinked data folder must still count."""

from pathlib import Path

from zotwise.cli import _in_corpus


def test_a_record_under_a_symlinked_data_folder_is_in_the_corpus(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "out" / "0.6.1").mkdir(parents=True)
    record = real / "out" / "0.6.1" / "K1.json"
    record.write_text("{}")
    (tmp_path / "data").symlink_to(real)
    out_dir = tmp_path / "data" / "out"
    assert _in_corpus(record, out_dir)
    assert _in_corpus(real / "out", out_dir)
    assert _in_corpus(out_dir / "0.6.1" / "K1.json", out_dir)


def test_a_version_folder_or_a_record_elsewhere_is_not(tmp_path: Path) -> None:
    out_dir = tmp_path / "data" / "out"
    (out_dir / "0.6.1").mkdir(parents=True)
    other = tmp_path / "elsewhere" / "K1.json"
    other.parent.mkdir()
    other.write_text("{}")
    assert not _in_corpus(out_dir / "0.6.1", out_dir)
    assert not _in_corpus(other, out_dir)
