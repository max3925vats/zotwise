"""The value the code runs with for each config.toml key, for `config show`.

Read from the loaded Config, so a key left out shows what the code actually uses, not what the template
suggests: several template values (model, zotero_api, the related-paper cut-offs) are only suggestions, and
left out the code has none at all. When config.toml does not load, a Config of every default stands in for
the keys left out.

An empty value is shown by what it does: `off` where it turns a feature off, a short phrase where it means
something else (the whole library, none, not set and needed), and the resolved value where the code looks
elsewhere (another key, a built-in list).
"""

from datetime import date
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, Tuple

from ..config import Config

__all__ = ["EMPTY_MEANS", "OFF_WHEN_EMPTY", "REQUIRED", "RESOLVED", "UNKNOWN", "ZERO_MEANS", "ZERO_OFF",
           "fallback_config", "in_force", "text_for"]

# Stands for "the code's value cannot be read": config.toml does not load and the key is set in it.
UNKNOWN = object()

REQUIRED = frozenset({"vault_root", "data_dir"})

# Left empty, the feature these keys feed is off.
OFF_WHEN_EMPTY = frozenset({
    "embedding_model", "embedding_revision", "related_min_similarity", "related_min_shared_refs",
    "related_min_coupling", "extract_refusal_models", "summary_refusal_models", "equations_refusal_models",
    "consolidate_refusal_models", "map_refusal_models", "triage_refusal_models", "discovery_cuts",
    "anthropic_key_expires", "scholar_imap_user", "discovery_add_collection", "discovery_feeds",
})

# Set to 0, these are off too, and 0 for check_workers is a count of its own.
ZERO_OFF = frozenset({"discovery_bulk_import_warn", "discovery_note_top_not", "alert_title_min_coverage",
                      "discovery_slim_after_days"})
ZERO_MEANS = {"check_workers": "0: the core count minus 1, at least 1",
              "alerts_raw_keep_days": "0: every cached alert file is kept"}

# Left empty, these mean something other than off.
EMPTY_MEANS: Dict[str, str] = {
    "zotero_api": "not set: Zotero commands and ingest refuse",
    "zotero_data_dir": "not set: ingest refuses",
    "model": "not set: ingest refuses",
    "priority_collections": "none: no collection goes first",
    "scope_collections": "none: the whole library",
    "check_known_bad": "none",
    "docling_page_marker": "none: the Markdown carries no page markers",
    "crossref_mailto": "not set: Crossref requests carry no contact address",
    "arxiv_mailto": "not set: arXiv requests carry no contact address",
    "extract_md_skill_dir": "not set: needed only when extract_input is md or mixed",
    "extract_mixed_skill_dir": "not set: needed only when extract_input is md or mixed",
    "ask_eval_file": "not set: give it with --questions-file",
    "ask_skill_dir": "not set: give it with --skill-dir",
    "triage_interests_file": "not set: triage judges against the hubs",
    "discovery_reference_collections": "none: discovery learns from every library paper",
    "scholar_imap_backlog_users": "none",
    "scholar_imap_hosts": "none named: every account uses imap.gmail.com",
    "scholar_imap_mailboxes": "none named: every account reads its All Mail",
}


def _title_rule(cfg: Config) -> Any:
    from ..discovery.alerts.match import TitleRule
    return TitleRule.from_config(cfg)


def _page_hosts(cfg: Config) -> Any:
    from ..discovery.alerts.page import DEFAULT_PAGE_HOSTS
    return cfg.alert_page_hosts if cfg.alert_page_hosts is not None else DEFAULT_PAGE_HOSTS


# Empty here means the code takes the value from elsewhere: the reader, and what the shown value is.
RESOLVED: Dict[str, Tuple[Callable[[Config], Any], str]] = {
    "ask_model": (lambda cfg: cfg.ask_model or cfg.model, "the value of model"),
    "ask_effort": (lambda cfg: cfg.ask_effort or cfg.effort, "the value of effort"),
    "alert_title_min_ratio": (lambda cfg: _title_rule(cfg).min_ratio, "the title rule's own"),
    "alert_title_min_coverage": (lambda cfg: _title_rule(cfg).min_coverage, "the title rule's own"),
    "alert_page_hosts": (_page_hosts, "the built-in list"),
}

# Folder keys kept together in the vault layout: the attribute each is read from.
_LAYOUT = {"paper_dir": "paper_dir", "hub_dir": "hub_dir", "briefing_concepts_dir": "briefing_dir",
           "hub_sparse_dir": "sparse_dir"}


def fallback_config() -> Config:
    """A Config of every default, for when config.toml does not load (the two required folders left empty)."""
    return Config(vault_root=Path(""), data_dir=Path(""))


def _plain(name: str, value: Any) -> Any:
    """The value as config.toml would hold it: paths and dates as text, tuples as lists, model lists as
    `model:effort`, the address-keyed tables as tables."""
    if name.endswith("_refusal_models"):
        return [f"{m}:{e}" for m, e in value]
    if name in ("scholar_imap_hosts", "scholar_imap_mailboxes"):
        return {k: list(v) if isinstance(v, tuple) else v for k, v in value}
    if isinstance(value, (PurePath, date)):
        return str(value)
    if isinstance(value, tuple):
        return [_plain("", v) for v in value]
    return value


def _table_value(cfg: Config, name: str) -> Any:
    from ..usage_caps import BUILT_IN, caps_for
    table, _, key = name.rpartition(".")
    if table == "usage":
        return dict(cfg.usage.defaults).get(key, (BUILT_IN.get(key),))[0]
    if table.startswith("usage."):
        return getattr(caps_for(cfg, table.split(".", 1)[1]), key, None)
    holder = {"weekly_run": cfg.weekly_run, "discovery_run": cfg.discovery_run, "control": cfg.control}.get(table)
    return getattr(holder, key, None) if holder is not None else None


def in_force(cfg: Config, name: str) -> Any:
    """The value the code uses for the key, as config.toml would hold it; None when the code has none."""
    if name in RESOLVED:
        return _plain(name, RESOLVED[name][0](cfg))
    if name in _LAYOUT:
        return _plain(name, getattr(cfg.layout, _LAYOUT[name]))
    if "." in name:
        return _table_value(cfg, name)
    return _plain(name, getattr(cfg, name, None))


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def text_for(name: str, value: Any, render: Callable[[Any], str]) -> Tuple[str, bool]:
    """How a value in force reads, and whether it turns the feature off."""
    if value is UNKNOWN:
        return "unknown (config.toml does not load)", False
    # Before the resolved keys: alert_title_min_coverage is both, and set to 0 it is off, not the rule's own.
    if value == 0 and not isinstance(value, bool) and name in ZERO_OFF:
        return "off", True
    if name in RESOLVED:
        if _empty(value):
            # Its source is unset too (ask_model with no model): say so rather than print an empty value.
            return f"not set ({RESOLVED[name][1]}, which is not set either)", False
        return f"{render(value)} ({RESOLVED[name][1]})", False
    if value == 0 and not isinstance(value, bool):
        if name in ZERO_MEANS:
            return ZERO_MEANS[name], False
    if _empty(value):
        if name in REQUIRED:
            return "not set: required", False
        if name in OFF_WHEN_EMPTY:
            return "off", True
        if name in EMPTY_MEANS:
            return EMPTY_MEANS[name], False
    return render(value), False

