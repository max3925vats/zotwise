"""The concept map's settings: the naming model, effort and refusal list a config that sets none of them gets, and
the `[usage.map]` caps the naming session is checked against."""

from pathlib import Path
from types import SimpleNamespace

from zotwise.conceptmap import command
from zotwise.config import load_config

from test_sunday_usage import usage_log


def _config(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path / "vault"}"\ndata_dir = "{tmp_path / "data"}"\n{extra}',
                    encoding="utf-8")
    return path


def test_a_config_that_sets_nothing_names_the_map_on_opus_at_high_effort_with_no_fallback(tmp_path):
    cfg = load_config(_config(tmp_path))
    assert (cfg.map_model, cfg.map_effort, cfg.map_refusal_models) == ("claude-opus-5-6", "high", ())
    opts = command._options(cfg, SimpleNamespace())
    assert (opts.model, opts.effort) == ("claude-opus-5-6", "high")


def test_the_naming_session_stops_at_the_usage_map_caps_not_the_shared_ones(tmp_path):
    # 50% of the 5-hour window is under the shared cap (90) and over the map's own (40).
    cfg = load_config(_config(tmp_path, "[usage.map]\nfive_hour_max = 40\n"))
    usage_log(cfg.data_dir, 0.5, 0.1)
    opts = command._options(cfg, SimpleNamespace())
    assert opts.usage is not None
    why = opts.usage()
    assert why and "40" in why, why
    # Without the table the shared caps apply, and 50% passes.
    shared = load_config(_config(tmp_path))
    assert command._options(shared, SimpleNamespace()).usage() is None
