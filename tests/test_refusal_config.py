"""The per-step refusal fallback lists in config.toml, empty by default."""

from pathlib import Path

import pytest

from zotwise.config import ConfigError, load_config

KEYS = ("extract_refusal_models", "summary_refusal_models", "equations_refusal_models", "consolidate_refusal_models")
OPUS5 = ("claude-opus-5", "high")
SONNET = ("claude-sonnet-5-5", "medium")


def _cfg(tmp_path: Path, extra: str = ""):
    path = tmp_path / "config.toml"
    path.write_text('vault_root = "v"\ndata_dir = "d"\nmodel = "claude-opus-5-6"\n' + extra)
    return load_config(path)


def test_every_list_is_empty_by_default_and_in_the_example(tmp_path):
    cfg = _cfg(tmp_path)
    assert all(getattr(cfg, k) == () for k in KEYS)
    example = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text()
    for key in KEYS:
        assert f"\n{key} = []" in example, key
    assert 'extract_refusal_models = ["claude-opus-5-5:high", "claude-opus-5:high"]' in example


def test_the_examples_commented_lists_load_once_uncommented(tmp_path):
    example = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text()
    for key in KEYS:
        line = next(x for x in example.splitlines() if x.startswith("#") and f"  {key} = [" in x)
        got = getattr(_cfg(tmp_path, line.lstrip("# ") + "\n"), key)
        assert got == (("claude-opus-5-5", "high"), OPUS5), key


def test_a_list_is_parsed_in_order_as_triage_refusal_models_is(tmp_path):
    cfg = _cfg(tmp_path, 'extract_refusal_models = ["claude-opus-5:high", "claude-sonnet-5-5:medium"]\n')
    assert cfg.extract_refusal_models == (OPUS5, SONNET)
    with pytest.raises(ConfigError, match="summary_refusal_models: 'claude-opus-5' is not MODEL:EFFORT"):
        _cfg(tmp_path, 'summary_refusal_models = ["claude-opus-5"]\n')


@pytest.mark.parametrize("line, key", [
    ('extract_refusal_models = ["claude-opus-5-6:high"]', "extract_refusal_models"),
    ('summary_refusal_models = ["claude-opus-5-6:high"]', "summary_refusal_models"),
    ('equations_refusal_models = ["claude-opus-5-6:high"]', "equations_refusal_models"),
    ('consolidate_refusal_models = ["claude-opus-5-6:high"]', "consolidate_refusal_models"),
])
def test_a_list_naming_the_steps_own_model_and_effort_is_an_error(tmp_path, line, key):
    with pytest.raises(ConfigError, match=key):
        _cfg(tmp_path, line + "\n")


@pytest.mark.parametrize("key", ["extract_refusal_models", "summary_refusal_models", "equations_refusal_models"])
def test_the_steps_own_model_at_another_effort_is_an_error_where_refusals_are_per_model(tmp_path, key):
    # Holds and marks are kept per model, so the entry would always be passed over.
    with pytest.raises(ConfigError, match=f"{key} names claude-opus-5-6, the step's own model; refusals are held"):
        _cfg(tmp_path, f'{key} = ["claude-opus-5:high", "claude-opus-5-6:max"]\n')


def test_consolidate_allows_its_own_model_at_another_effort(tmp_path):
    assert _cfg(tmp_path, 'consolidate_refusal_models = ["claude-opus-5-6:max"]\n').consolidate_refusal_models == \
        (("claude-opus-5-6", "max"),)


def test_triage_refusal_models_naming_triage_model_and_effort_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="triage_refusal_models names claude-opus-5:medium, the step's own model"):
        _cfg(tmp_path, 'triage_model = "claude-opus-5"\ntriage_effort = "medium"\n'
                       'triage_refusal_models = ["claude-sonnet-5-5:medium", "claude-opus-5:medium"]\n')
    # Another effort of the same model is a real second try, as for consolidate.
    assert _cfg(tmp_path, 'triage_model = "claude-opus-5"\ntriage_effort = "medium"\n'
                          'triage_refusal_models = ["claude-opus-5:high"]\n').triage_refusal_models == \
        (("claude-opus-5", "high"),)
