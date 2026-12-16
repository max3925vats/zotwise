"""config.toml reading."""

from pathlib import Path

import pytest

from zotwise.config import ConfigError, load_config
from zotwise.render.paths import DEFAULT_LAYOUT


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_unknown_key_is_an_error_naming_it(tmp_path):
    path = _write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\nembeding_model = "BAAI/bge-base-en-v1.5"\n')
    with pytest.raises(ConfigError, match="embeding_model"):
        load_config(path)


def test_every_documented_key_is_accepted(tmp_path):
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    cfg = load_config(_write(tmp_path, example.read_text()))
    assert cfg.data_dir.is_absolute()


def test_secrets_stay_out_of_the_repr(tmp_path):
    cfg = load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\nhf_token = "hf_secret"\n'
                                       'crossref_mailto = "me@example.org"\n'))
    assert cfg.hf_token == "hf_secret" and "hf_secret" not in repr(cfg) and "me@example.org" not in repr(cfg)


# The ingest keys and their defaults.

def test_ingest_defaults_when_absent(tmp_path):
    cfg = load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\n'))
    assert cfg.effort == "high" and cfg.effort_missing
    assert (cfg.ingest_limit, cfg.extract_tag, cfg.scope_collections) == (5, "extract", ())
    assert cfg.item_types == ("journalArticle", "conferencePaper", "preprint", "report", "magazineArticle",
                              "bookSection")
    assert (cfg.openalex_refetch_days, cfg.crossref_retry_days) == (180, 90)
    assert (cfg.unmatched_signal_share, cfg.unmatched_signal_min, cfg.related_max, cfg.related_top_content) == \
        (0.4, 5, 5, 10)
    assert cfg.layout == DEFAULT_LAYOUT


def test_example_documents_every_ingest_key_with_its_default(tmp_path):
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    text = example.read_text()
    for key in ("effort", "ingest_limit", "item_types", "extract_tag", "scope_collections", "openalex_refetch_days",
                "crossref_retry_days", "unmatched_signal_share", "unmatched_signal_min", "related_max",
                "related_top_content", "paper_dir", "hub_dir", "briefing_concepts_dir"):
        assert f"\n{key} = " in text, key
    cfg = load_config(_write(tmp_path, text))
    (tmp_path / "bare").mkdir()
    defaults = load_config(_write(tmp_path / "bare", 'vault_root = "v"\ndata_dir = "d"\n'))
    assert not cfg.effort_missing
    for name in ("effort", "ingest_limit", "item_types", "extract_tag", "scope_collections", "openalex_refetch_days",
                 "crossref_retry_days", "unmatched_signal_share", "unmatched_signal_min", "related_max",
                 "related_top_content", "layout"):
        assert getattr(cfg, name) == getattr(defaults, name), name


def test_unknown_effort_names_the_allowed_levels(tmp_path):
    with pytest.raises(ConfigError, match="low, medium, high, xhigh, max"):
        load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\neffort = "extreme"\n'))


@pytest.mark.parametrize("line,match", [
    ('paper_dir = "Literature/../Papers"', "must not contain '..'"),
    ('hub_dir = "/Users/example/Hubs"', "not absolute"),
    ('hub_dir = "Literature/Extractions/Hubs"', "paper_dir .* and hub_dir .* overlap"),
    ('hub_dir = "Concepts/Literature"', "hub_dir .* and briefing_concepts_dir .* overlap"),
    ('paper_dir = "concepts"', "paper_dir .* and briefing_concepts_dir .* overlap"),
    ('ingest_limit = 0', "ingest_limit must be an integer of at least 1"),
    ('item_types = "journalArticle"', "item_types must be a list"),
    ('unmatched_signal_share = 40', "unmatched_signal_share must be a number above 0 and at most 1"),
])
def test_bad_settings_are_config_errors(tmp_path, line, match):
    with pytest.raises(ConfigError, match=match):
        load_config(_write(tmp_path, f'vault_root = "v"\ndata_dir = "d"\n{line}\n'))


def test_summaries_keys_default_and_the_example_documents_them(tmp_path):
    cfg = load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\n'))
    assert (cfg.summary_min_papers, cfg.explainer_long_min_papers, cfg.summary_refresh_min_added,
            cfg.summary_model, cfg.summary_effort) == (3, 5, 2, "claude-opus-5-5", "high")
    example = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text()
    for key in ("summary_min_papers", "explainer_long_min_papers", "summary_refresh_min_added", "summary_model",
                "summary_effort"):
        assert f"\n{key} = " in example, key
    (tmp_path / "ex").mkdir()
    documented = load_config(_write(tmp_path / "ex", example))
    for name in ("summary_min_papers", "explainer_long_min_papers", "summary_refresh_min_added", "summary_model",
                 "summary_effort"):
        assert getattr(documented, name) == getattr(cfg, name), name


@pytest.mark.parametrize("line,match", [
    ('summary_min_papers = 0', "summary_min_papers must be an integer of at least 1"),
    ('explainer_long_min_papers = 2', "explainer_long_min_papers must be at least summary_min_papers"),
    ('summary_refresh_min_added = 1.5', "summary_refresh_min_added must be an integer"),
    ('summary_effort = "huge"', "summary_effort 'huge' unknown"),
    ('summary_model = ""', "summary_model must be a non-empty string"),
])
def test_bad_summaries_settings_are_config_errors(tmp_path, line, match):
    with pytest.raises(ConfigError, match=match):
        load_config(_write(tmp_path, f'vault_root = "v"\ndata_dir = "d"\n{line}\n'))


@pytest.mark.parametrize("value", ['""', '"   "'])
def test_an_empty_model_is_refused_at_load(tmp_path, value):
    # Left out, ingest refuses later with its own message; set but empty is a typo caught here.
    with pytest.raises(ConfigError, match="model must be a non-empty string"):
        load_config(_write(tmp_path, f'vault_root = "v"\ndata_dir = "d"\nmodel = {value}\n'))
    assert load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\n')).model is None


def test_discovery_feeds_and_overlap(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    cfg = load_config(_write(tmp_path, base))
    assert cfg.discovery_overlap_days == 7 and "journal" in cfg.discovery_feeds and len(cfg.discovery_feeds) == 10
    cfg = load_config(_write(tmp_path, base + 'discovery_feeds = ["journal", "topic"]\ndiscovery_overlap_days = 0\n'))
    assert cfg.discovery_feeds == ("journal", "topic") and cfg.discovery_overlap_days == 0
    with pytest.raises(ConfigError, match="discovery_feeds: unknown feed 'journals'"):
        load_config(_write(tmp_path, base + 'discovery_feeds = ["journals"]\n'))


def test_scholar_imap_accounts(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    cfg = load_config(_write(tmp_path, base))
    assert cfg.scholar_imap_user == "" and cfg.scholar_imap_backlog_users == ()
    cfg = load_config(_write(tmp_path, base + 'scholar_imap_user = "alerts@example.org"\n'
                             'scholar_imap_backlog_users = ["main@example.org"]\n'))
    assert cfg.scholar_imap_user == "alerts@example.org"
    assert cfg.scholar_imap_backlog_users == ("main@example.org",)
    # The addresses are not secrets but never appear in a printed Config.
    assert "example.org" not in repr(cfg)
    with pytest.raises(ConfigError, match="scholar_imap_backlog_users may not repeat scholar_imap_user"):
        load_config(_write(tmp_path, base + 'scholar_imap_user = "Alerts@Example.org"\n'
                           'scholar_imap_backlog_users = ["alerts@example.org "]\n'))
    with pytest.raises(ConfigError, match="scholar_imap_user must be a string"):
        load_config(_write(tmp_path, base + 'scholar_imap_user = 3\n'))
    with pytest.raises(ConfigError, match="scholar_imap_backlog_users must be a list"):
        load_config(_write(tmp_path, base + 'scholar_imap_backlog_users = "main@example.org"\n'))


def test_scholar_imap_hosts_and_mailboxes(tmp_path):
    base = ('vault_root = "v"\ndata_dir = "d"\nscholar_imap_user = "alerts@example.org"\n'
            'scholar_imap_backlog_users = ["main@example.org", "me@icloud.example"]\n')
    cfg = load_config(_write(tmp_path, base))
    assert cfg.imap_host("alerts@example.org") == "imap.gmail.com" and cfg.imap_mailboxes("me@icloud.example") == ()
    cfg = load_config(_write(tmp_path, base + '[scholar_imap_hosts]\n"Me@iCloud.example" = "imap.mail.me.com"\n'
                             '[scholar_imap_mailboxes]\n"me@icloud.example" = ["Scholar", "INBOX", "Scholar"]\n'))
    assert cfg.imap_host("me@icloud.example") == "imap.mail.me.com"
    assert cfg.imap_host("main@example.org") == "imap.gmail.com"
    assert cfg.imap_mailboxes("me@icloud.example") == ("Scholar", "INBOX")
    assert "example" not in repr(cfg)
    with pytest.raises(ConfigError, match="the host must be one of imap.gmail.com, imap.mail.me.com") as err:
        load_config(_write(tmp_path, base + '[scholar_imap_hosts]\n"me@icloud.example" = "imap.evil.example"\n'))
    assert "me@icloud" not in str(err.value)
    with pytest.raises(ConfigError, match="names an address that is not in scholar_imap_user") as err:
        load_config(_write(tmp_path, base + '[scholar_imap_hosts]\n"other@example.org" = "imap.mail.me.com"\n'))
    assert "other@" not in str(err.value)
    with pytest.raises(ConfigError, match="a non-empty list of mailbox names"):
        load_config(_write(tmp_path, base + '[scholar_imap_mailboxes]\n"me@icloud.example" = []\n'))
    with pytest.raises(ConfigError, match="must be a table"):
        load_config(_write(tmp_path, base.replace("\n", "\n", 1) + 'scholar_imap_hosts = "x"\n'))


def test_account_tag_is_stable_and_case_insensitive():
    from zotwise.config import account_tag
    tag = account_tag("alerts@example.org")
    assert len(tag) == 8 and all(c in "0123456789abcdef" for c in tag)
    assert account_tag(" Alerts@Example.ORG ") == tag
    assert account_tag("main@example.org") != tag
    import hashlib
    assert tag == hashlib.sha256(b"alerts@example.org").hexdigest()[:8]


def test_check_values_default_to_the_approved_ones(tmp_path):
    # Absent or empty takes the default, the suspect rule's too.
    for extra in ("", 'check_title_threshold = ""\ncheck_suspect_rows = ""\n'):
        cfg = load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\n' + extra))
        assert (cfg.check_quote_threshold, cfg.check_title_threshold) == (80.0, 85.0)
        assert (cfg.check_unreadable_min_chars, cfg.check_unreadable_max_bad_share) == (200, 0.05)
        assert (cfg.check_suspect_rows, cfg.check_suspect_share) == (5, 0.33)
        assert cfg.gate_configured and cfg.checks_configured
    cfg = load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\ncheck_title_threshold = 90\n'))
    assert cfg.check_title_threshold == 90.0


def test_the_known_bad_list_is_optional_and_checked(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    assert load_config(_write(tmp_path, base)).check_known_bad == ()
    cfg = load_config(_write(tmp_path, base + 'check_known_bad = ["TEST0001", "TEST0002"]\n'))
    assert cfg.check_known_bad == ("TEST0001", "TEST0002")
    with pytest.raises(ConfigError, match="check_known_bad must be a list"):
        load_config(_write(tmp_path, base + 'check_known_bad = "TEST0001"\n'))


def test_the_retired_consolidate_route_keys_load_with_one_warning(tmp_path, capsys, monkeypatch):
    """Consolidate runs on the subscription only; an old config.toml still loads. The warning goes to stderr
    whatever --verbose says, once per process, as every other old key's does, so it is seen and moved."""
    import zotwise.config as config_mod
    monkeypatch.setattr(config_mod, "_WARNED", set())
    text = 'vault_root = "v"\ndata_dir = "d"\nconsolidate_route = "batch_api"\nconsolidate_fallback = "none"\n'
    cfg = load_config(_write(tmp_path, text))
    load_config(_write(tmp_path, text))
    warnings = [x for x in capsys.readouterr().err.splitlines() if x.startswith("warning: ")]
    assert len(warnings) == 1 and "consolidate_route and consolidate_fallback ignored" in warnings[0]
    assert "subscription only" in warnings[0] and not hasattr(cfg, "consolidate_route")


def test_unmatched_signal_share_and_map_place_min_share_are_read_from_their_own_keys(tmp_path):
    # The two shares once shared one variable in the loader, so setting either changed both.
    cfg = load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\n'
                                       'unmatched_signal_share = 0.25\nmap_place_min_share = 0.7\n'))
    assert (cfg.unmatched_signal_share, cfg.map_place_min_share) == (0.25, 0.7)


# The two contact addresses, each sent to one service only.

def test_arxiv_mailto_is_its_own_key_and_empty_by_default(tmp_path):
    assert load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\n')).arxiv_mailto is None
    (tmp_path / "one").mkdir()
    cfg = load_config(_write(tmp_path / "one", 'vault_root = "v"\ndata_dir = "d"\n'
                                               'crossref_mailto = "c@example.org"\narxiv_mailto = ""\n'))
    # An empty arXiv contact stays empty: the Crossref address is never borrowed for arXiv.
    assert (cfg.crossref_mailto, cfg.arxiv_mailto) == ("c@example.org", None)
    (tmp_path / "two").mkdir()
    cfg = load_config(_write(tmp_path / "two", 'vault_root = "v"\ndata_dir = "d"\narxiv_mailto = "a@example.org"\n'))
    assert (cfg.crossref_mailto, cfg.arxiv_mailto) == (None, "a@example.org")
    assert "a@example.org" not in repr(cfg)


def test_arxiv_mailto_must_be_a_string(tmp_path):
    with pytest.raises(ConfigError, match="arxiv_mailto must be a string"):
        load_config(_write(tmp_path, 'vault_root = "v"\ndata_dir = "d"\narxiv_mailto = 3\n'))


def test_every_fallback_is_none_when_config_sets_none(tmp_path):
    # A config.toml with no fallback key at all: no step sends anything to the Batch API by itself.
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path / "vault"}"\ndata_dir = "{tmp_path / "data"}"\n')
    cfg = load_config(path)
    fallbacks = {name: getattr(cfg, name) for name in dir(cfg) if name.endswith("_fallback")}
    assert set(fallbacks) >= {"extract_fallback", "summary_fallback", "equations_fallback", "triage_fallback"}
    assert set(fallbacks.values()) == {"none"}, fallbacks
