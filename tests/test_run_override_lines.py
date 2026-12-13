"""The "for this run only" lines: said only when --model or --effort was given and differs from config.toml.
`zotwise map name` passes the raw options, so a run without them must print nothing, never "model None"."""

import argparse
import io
from pathlib import Path

from zotwise.config import load_config
from zotwise.conceptmap.command import _naming_ready
from zotwise.run_options import override_lines

CONFIG_TOML = 'vault_root = "v"\ndata_dir = "d"\nmap_model = "claude-opus-5-5"\nmap_effort = "high"\n'


def _cfg(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TOML)
    return load_config(path)


def test_no_override_given_says_nothing():
    assert override_lines(None, None, "claude-opus-5-5", "high") == []


def test_a_given_override_is_still_said():
    lines = override_lines("claude-sonnet-5-5", None, "claude-opus-5-5", "high")
    assert lines == ["  model claude-sonnet-5-5 for this run only (config.toml: claude-opus-5-5)"]
    lines = override_lines(None, "low", "claude-opus-5-5", "high")
    assert lines == ["  effort low for this run only (config.toml: high)"]


def test_an_override_equal_to_config_says_nothing():
    assert override_lines("claude-opus-5-5", "high", "claude-opus-5-5", "high") == []


def test_map_naming_without_overrides_prints_no_override_line(tmp_path):
    out = io.StringIO()
    args = argparse.Namespace(model=None, effort=None, no_fallback=False)
    assert _naming_ready(_cfg(tmp_path), args, out)
    text = out.getvalue()
    assert "for this run only" not in text and "None" not in text


def test_map_naming_with_overrides_prints_them(tmp_path):
    out = io.StringIO()
    args = argparse.Namespace(model="claude-sonnet-5-5", effort="xhigh", no_fallback=False)
    assert _naming_ready(_cfg(tmp_path), args, out)
    text = out.getvalue()
    assert "model claude-sonnet-5-5 for this run only (config.toml: claude-opus-5-5)" in text
    assert "effort xhigh for this run only (config.toml: high)" in text
