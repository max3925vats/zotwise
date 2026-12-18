"""Load and check config.toml at the repo root: machine paths and every run setting.

Read once per command and passed down. Every setting has a default, so a
config.toml without it behaves as before.
"""

import hashlib
import re
import sys
import tomllib
from datetime import date
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Optional, Tuple, Type, Union, overload

from .render.paths import (ANSWERS_DIR, BRIEFING_CONCEPTS_DIR, DEFAULT_LAYOUT, DISCOVERY_DIR, HUB_DIR, MAP_DIR,
                           PAPER_DIR, RUNS_DIR, LayoutError, VaultLayout, check_answers_dir, check_discovery_dir, check_layout, check_map_dir,
                           check_runs_dir)
from . import subscription_only
from .control.settings import ControlCaps, ControlError, parse_control
from .discovery_schedule import DiscoveryRun, DiscoveryRunError, parse_discovery_run
from .weekly_settings import WeeklyRun, WeeklyRunError, parse_weekly_run
from .usage_caps import UsageError, UsageTable, parse_usage
from .run_keys import KEYS as RUN_KEYS, RunKeyError, model_efforts, refusal_lists, retired_warning, run_keys
from . import run_keys as rk

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = REPO_ROOT / "config.toml"
# The IMAP hosts an alert account may use; the first is the default.
IMAP_HOSTS = ("imap.gmail.com", "imap.mail.me.com")


# Every discovery feed, in its fixed order.
DISCOVERY_FEEDS = ("journal", "topic", "author", "europepmc", "preprint", "scholar_alert", "citation", "s2_similar",
                   "keyword", "s2_recs")
# The staged cuts, each built off and switched on by naming it in `discovery_cuts`.
DISCOVERY_CUTS = ("types", "retired", "primary_topic", "centered", "language", "notices", "retracted",
                  "no_identifier")
# Whether a learned score may replace the cold one, and which learned model.
DISCOVERY_LEARNED = ("auto", "off")
DISCOVERY_LEARNED_MODELS = ("logistic", "boosted")
# The triage routes, and where batches go after a usage limit.
TRIAGE_ROUTES = ("subscription", "batch_api")
TRIAGE_FALLBACKS = ("batch_api", "none")
# Opus 5 at medium won the triage trial: it matched the hand calls as well as Opus 5.5 and refused none,
# where Opus 5.5 refused whole batches on the safety check, so Opus 5.5 is not used.
DEFAULT_TRIAGE_MODEL = "claude-opus-5"
DEFAULT_TRIAGE_EFFORT = "medium"
# The models tried in order, as MODEL:EFFORT, for papers the main one refuses.
DEFAULT_TRIAGE_REFUSAL_MODELS = ("claude-sonnet-5-5:medium",)
# Data Visualization and Analytics, Statistical Methods and Applications: broad topics that brought in
# about 125 papers a week above the bar, almost all off the library's interests.
DEFAULT_TOPIC_EXCLUDE = ("T10799", "T13141")
DEFAULT_API_USD_CAP = 20.0
# The cosine similarity a hub's best group needs in the map's second placement pass, calibrated on the library by
# leaving one placed hub out at a time: the lowest bar at which 95 percent of the hubs placed land in their own group.
DEFAULT_MAP_MIN_SIMILARITY = 0.3


class ConfigError(Exception):
    """config.toml is missing, unreadable, incomplete, or carries a key zotwise does not know."""


# Every key config.toml may carry. Anything else is an error naming it: a typo such as
# `embeding_model` would otherwise leave a feature silently off.
KNOWN_KEYS = frozenset({
    "vault_root", "data_dir", "zotero_api", "zotero_data_dir", "model", "priority_collections",
    "crossref_mailto", "arxiv_mailto", "hf_token", "embedding_model", "embedding_revision",
    # Secrets, never printed; then the feeds a run uses and the window overlap.
    "openalex_api_key", "s2_api_key", "discovery_feeds", "discovery_overlap_days", "discovery_cuts",
    "discovery_learned", "discovery_learned_model",
    # Library collections discovery ignores (learning only), the bulk-import warning, the note's passed-over
    # section, and the collection ticked papers are added to.
    "discovery_reference_collections", "discovery_bulk_import_warn", "discovery_note_top_not",
    "discovery_add_collection",
    # The nightly collect-only run: on or off, its time, and how long it waits for a held lock.
    "discovery_collect_nightly", "discovery_collect_time", "discovery_collect_wait_hours",
    # Explore: how far back citers and similar papers go, the classics line, and the size guard.
    "explore_years", "explore_classics_line", "explore_max_papers",
    "discovery_dir", "triage_mode", "triage_fallback", "triage_model", "triage_effort", "api_usd_cap_per_run",
    "anthropic_key_expires", "triage_refusal_models", "topic_exclude", "triage_interests_file",
    # The monthly recheck of preprints for a published version.
    "preprint_recheck_days", "preprint_recheck_per_run", "preprint_recheck_years",
    # Store upkeep (`discovery tidy`): when an old below-bar paper becomes a seen record, and how long a parsed
    # alert's raw .eml is kept.
    "discovery_slim_after_days", "alerts_raw_keep_days",
    # The Scholar Alerts accounts (addresses, never printed).
    "scholar_imap_user", "scholar_imap_backlog_users", "scholar_imap_hosts", "scholar_imap_mailboxes",
    # The alert title match cut-offs (coverage 0 is off). `alert_title_rule` is gone: known so an old config
    # still loads, with one warning.
    "alert_title_rule", "alert_title_min_ratio", "alert_title_min_coverage", "alert_page_hosts",
    "related_min_similarity", "related_min_shared_refs", "related_min_coupling",
    # Check thresholds set by calibration, unset ("") until approved.
    "check_quote_threshold", "check_title_threshold", "check_unreadable_min_chars", "check_unreadable_max_bad_share",
    "check_suspect_rows", "check_suspect_share", "check_known_bad", "logs_warn_gb",
    # Ingest and render settings.
    "effort", "ingest_limit", "item_types", "extract_tag", "scope_collections", "openalex_refetch_days",
    "crossref_retry_days", "unmatched_signal_share", "unmatched_signal_min", "related_max", "related_top_content",
    "paper_dir", "hub_dir", "briefing_concepts_dir", "hub_sparse_dir",
    # Consolidate.
    "consolidate_model", "consolidate_effort",
    # Concept summaries.
    "summary_min_papers", "explainer_long_min_papers", "summary_refresh_min_added", "summary_model",
    "summary_effort",
    # Equations fill.
    "equations_model", "equations_effort",
    # The concept map: its note folder, the share a new hub's best group needs, the similarity its second pass by
    # meaning needs, the naming session.
    "map_dir", "map_place_min_share", "map_place_min_similarity", "map_model", "map_effort",
    # The ask tool server.
    "answers_dir",
    # The ask evaluation's question file, skill folder, model and effort. The two old usage keys still
    # load, as [usage.ask_eval] with a warning.
    "ask_eval_file", "ask_skill_dir", "ask_model", "ask_effort", "ask_five_hour_max", "ask_weekly_max",
    # The page marker of docling Markdown, a regex with one group.
    "docling_page_marker",
    # What an ingest session is given, and the Markdown skills' folders.
    "extract_input", "extract_md_skill_dir", "extract_mixed_skill_dir",
    # The weekly run's note folder and its [weekly_run] table; the discovery run's day and time.
    "runs_dir", "weekly_run", "discovery_run",
    # The usage caps, defaults and one sub-table per task (usage_caps.py).
    "usage",
    # How much one start from the app or a chat may take (control/settings.py).
    "control",
    # Logs: whether session transcripts keep what the tools returned.
    "keep_full_transcripts",
}) | RUN_KEYS
# The same names as ingest.input_modes.INPUT_MODES.
EXTRACT_INPUTS = ("pdf", "md", "mixed")
# The levels `claude --effort` takes.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "high"
DEFAULT_CONSOLIDATE_MODEL = "claude-opus-5-5"
DEFAULT_ITEM_TYPES = ("journalArticle", "conferencePaper", "preprint", "report", "magazineArticle", "bookSection")


# Set from the second calibration run.
DEFAULT_CHECK_QUOTE_THRESHOLD = 80.0
DEFAULT_CHECK_TITLE_THRESHOLD = 85.0       # applied to titles of 4 words or more (checks.attachments)
DEFAULT_CHECK_UNREADABLE_MIN_CHARS = 200
DEFAULT_CHECK_UNREADABLE_MAX_BAD_SHARE = 0.05
# The suspect rule on not_found quotes: at least this many, making up at least this share of a paper's quotes.
DEFAULT_CHECK_SUSPECT_ROWS = 5
DEFAULT_CHECK_SUSPECT_SHARE = 0.33


@dataclass(frozen=True)
class Config:
    vault_root: Path
    data_dir: Path
    # Optional so render-only setups keep working; `zotwise zotero` refuses to run without them.
    zotero_api: Optional[str] = None
    zotero_data_dir: Optional[Path] = None
    # Ingest. `zotwise ingest` refuses to run without a model.
    model: Optional[str] = None
    priority_collections: Tuple[str, ...] = ()
    # Crossref's polite-pool contact, never printed or logged; repr=False
    # keeps it out of any printed or logged Config.
    crossref_mailto: Optional[str] = field(default=None, repr=False)
    # arXiv's User-Agent contact, a key of its own so the Crossref address never goes to arXiv unasked;
    # None sends no address. Personal, so kept out of the repr like crossref_mailto.
    arxiv_mailto: Optional[str] = field(default=None, repr=False)
    # A secret, sent only to Hugging Face. repr=False keeps it out of any
    # printed or logged Config.
    hf_token: Optional[str] = field(default=None, repr=False)
    # Secrets, each sent only to its own service (the OpenAlex key
    # as a bearer header, never in a URL). repr=False keeps them out of any printed or logged Config.
    openalex_api_key: Optional[str] = field(default=None, repr=False)
    s2_api_key: Optional[str] = field(default=None, repr=False)
    # None (empty in config.toml) means not set yet: while embedding_model is None, ingest embeds
    # nothing and no note gains a related block.
    embedding_model: Optional[str] = None
    embedding_revision: Optional[str] = None
    related_min_similarity: Optional[float] = None
    related_min_shared_refs: Optional[int] = None
    related_min_coupling: Optional[float] = None
    # The thresholds and the unreadable cut-offs default to the values set from the second calibration run;
    # absent or empty in config.toml means the default. Any value set to None makes `zotwise check` refuse.
    check_quote_threshold: Optional[float] = DEFAULT_CHECK_QUOTE_THRESHOLD
    check_title_threshold: Optional[float] = DEFAULT_CHECK_TITLE_THRESHOLD
    check_unreadable_min_chars: Optional[int] = DEFAULT_CHECK_UNREADABLE_MIN_CHARS
    check_unreadable_max_bad_share: Optional[float] = DEFAULT_CHECK_UNREADABLE_MAX_BAD_SHARE
    check_suspect_rows: Optional[int] = DEFAULT_CHECK_SUSPECT_ROWS
    check_suspect_share: Optional[float] = DEFAULT_CHECK_SUSPECT_SHARE
    # Item keys whose attached PDF is known to be the wrong paper: calibration reports their titles on those
    # files as a set of its own. Library data, so it lives in config.toml, never in the code.
    check_known_bad: Tuple[str, ...] = ()
    # A regex whose one group is the page number of a page
    # marker in docling Markdown; empty means the Markdown carries none.
    docling_page_marker: str = ""
    # `pdf` (default, recommended), `md` or `mixed`, and the folders
    # of the Markdown skills those two need (not pinned here; checked when ingest starts).
    extract_input: str = "pdf"
    extract_md_skill_dir: Optional[Path] = None
    extract_mixed_skill_dir: Optional[Path] = None
    # The "Runs" block: each model step's route and fallback, how many
    # sessions at once, each session's timeout, how long a Batch API run polls, and the check's process count.
    extract_route: str = "subscription"
    extract_fallback: str = "none"
    summary_route: str = "subscription"
    summary_fallback: str = "none"
    equations_route: str = "subscription"
    equations_fallback: str = "none"
    session_workers: int = rk.DEFAULT_SESSION_WORKERS
    session_timeout_minutes: float = rk.DEFAULT_SESSION_TIMEOUT_MINUTES
    api_batch_max_wait_hours: float = rk.DEFAULT_API_BATCH_MAX_WAIT_HOURS
    api_batch_poll_minutes: int = rk.DEFAULT_API_BATCH_POLL_MINUTES
    check_workers: int = rk.DEFAULT_CHECK_WORKERS
    # False slims every session transcript once its run has read it (logs.slim); True keeps them whole.
    keep_full_transcripts: bool = False
    # `zotwise doctor` warns when data/logs holds more than this many gigabytes.
    logs_warn_gb: float = 2.0
    # The models tried, in order, after each step's own model refuses; empty (the default) is off.
    extract_refusal_models: Tuple[Tuple[str, str], ...] = ()
    summary_refusal_models: Tuple[Tuple[str, str], ...] = ()
    equations_refusal_models: Tuple[Tuple[str, str], ...] = ()
    consolidate_refusal_models: Tuple[Tuple[str, str], ...] = ()
    # Ingest settings, with their defaults. `effort_missing` is True when config.toml has no `effort`
    # line, so a run can say once that it used the default.
    effort: str = DEFAULT_EFFORT
    effort_missing: bool = False
    ingest_limit: int = 5
    item_types: Tuple[str, ...] = DEFAULT_ITEM_TYPES
    extract_tag: str = "extract"
    scope_collections: Tuple[str, ...] = ()
    openalex_refetch_days: int = 180
    crossref_retry_days: int = 90
    unmatched_signal_share: float = 0.4
    unmatched_signal_min: int = 5
    related_max: int = 5
    related_top_content: int = 10
    layout: VaultLayout = DEFAULT_LAYOUT
    # The pass 2 session's model and effort.
    consolidate_model: str = DEFAULT_CONSOLIDATE_MODEL
    consolidate_effort: str = DEFAULT_EFFORT
    # Which concepts get text, when a summary is refreshed, and the session's model and effort.
    summary_min_papers: int = 3
    explainer_long_min_papers: int = 5
    summary_refresh_min_added: int = 2
    summary_model: str = DEFAULT_CONSOLIDATE_MODEL
    summary_effort: str = DEFAULT_EFFORT
    # The equations fill session's model and effort.
    equations_model: str = DEFAULT_CONSOLIDATE_MODEL
    equations_effort: str = DEFAULT_EFFORT
    # The concept map's notes, beside the hub folder, and how a new hub is placed without a model.
    map_dir: PurePosixPath = MAP_DIR
    map_place_min_share: float = 0.4
    map_place_min_similarity: float = DEFAULT_MAP_MIN_SIMILARITY
    map_model: str = DEFAULT_CONSOLIDATE_MODEL
    map_effort: str = DEFAULT_EFFORT
    map_refusal_models: Tuple[Tuple[str, str], ...] = ()
    # The one folder `save_answer` writes, kept apart from the other vault folders.
    answers_dir: PurePosixPath = ANSWERS_DIR
    # `zotwise ask eval` defaults. None: not set (the paths then must come as options; the
    # model and effort then are `model` and `effort`).
    ask_eval_file: Optional[Path] = None
    ask_skill_dir: Optional[Path] = None
    ask_model: Optional[str] = None
    ask_effort: Optional[str] = None
    # The folder of the weekly run notes, and the run's schedule and caps.
    runs_dir: PurePosixPath = RUNS_DIR
    weekly_run: WeeklyRun = WeeklyRun()
    # The discovery run's day and time, resolved against the weekly run where a key is left empty.
    discovery_run: DiscoveryRun = DiscoveryRun()
    # The usage caps per task; read through usage_caps.caps_for(cfg, task).
    usage: UsageTable = UsageTable()
    # The size caps of one control start ([control]).
    control: ControlCaps = ControlCaps()
    # The feeds a discovery run uses, and how many days each window reaches back before
    # the last good run's start (ok, or partial: some feeds failed).
    discovery_feeds: Tuple[str, ...] = DISCOVERY_FEEDS
    discovery_overlap_days: int = 7
    # The staged cuts that are on (each is built off).
    discovery_cuts: Tuple[str, ...] = ()
    # Zotero collections whose papers discovery ignores: no seed, no score input, no example, no save label; they
    # still count as in the library. A collection covers its sub-collections.
    discovery_reference_collections: Tuple[str, ...] = ()
    # A day with more than this many library items added outside the Reference collections gets a line in the
    # weekly note's footer; 0 turns it off.
    discovery_bulk_import_warn: int = 50
    # The weekly note's collapsed list of the highest-scored papers triage called not; 0 hides it.
    discovery_note_top_not: int = 20
    # The Zotero collection that papers ticked in a discovery note are added to; empty turns adding off.
    discovery_add_collection: str = "zotwise discovery"
    # A collect-only run every night at this time (launchd, scripts/discovery_run.sh --install-nightly), so the
    # weekly run mostly triages; it waits up to this many hours for a held lock, then gives up for the night.
    discovery_collect_nightly: bool = True
    discovery_collect_time: str = "02:30"
    discovery_collect_wait_hours: int = 12
    # Explore: citers and similar papers published in the last this many years; a seed with more citers than
    # the classics line in that window keeps its similar papers but not its citers; an estimate above
    # explore_max_papers stops before pulling unless --yes.
    explore_years: int = 2
    explore_classics_line: int = 1000
    explore_max_papers: int = 3000
    # The Sunday run looks again for a published version of preprints last looked up this many days ago, at most
    # this many a run, and none posted more than this many years ago.
    preprint_recheck_days: int = 30
    preprint_recheck_per_run: int = 500
    preprint_recheck_years: int = 3
    # The tidy: a below-bar, never-triaged paper first seen longer ago than this becomes a seen record (0 never);
    # a parsed alert's cached .eml is deleted this long after it was fetched (0 keeps every file).
    discovery_slim_after_days: int = 183
    alerts_raw_keep_days: int = 30
    # Learned score: `off` keeps the cold score in use; the model the switch rule uses.
    discovery_learned: str = "auto"
    discovery_learned_model: str = "logistic"
    # OpenAlex topic IDs never followed, whatever the density rule says.
    topic_exclude: Tuple[str, ...] = DEFAULT_TOPIC_EXCLUDE
    # The vault folder of discovery notes, the triage route, its fallback
    # after a usage limit, the model and effort, and the most a Batch API run may cost.
    discovery_dir: PurePosixPath = DISCOVERY_DIR
    triage_mode: str = "subscription"
    triage_fallback: str = "none"
    triage_model: str = DEFAULT_TRIAGE_MODEL
    triage_effort: str = DEFAULT_TRIAGE_EFFORT
    # A versioned interests file a triage trial arm judges against in place of the hubs; None: not set.
    triage_interests_file: Optional[Path] = None
    # (model, effort) pairs tried in order for candidates the main model refuses alone.
    triage_refusal_models: Tuple[Tuple[str, str], ...] = tuple(
        (m, e) for m, _, e in (x.rpartition(":") for x in DEFAULT_TRIAGE_REFUSAL_MODELS))
    api_usd_cap_per_run: float = DEFAULT_API_USD_CAP
    # The day the Anthropic API key expires; None when not set.
    anthropic_key_expires: Optional[date] = None
    # The alerts account read weekly (empty turns the feed off), and the
    # accounts read only by the backlog. Not secrets, but never printed or logged: repr=False,
    # and output names them by account_tag.
    scholar_imap_user: str = field(default="", repr=False)
    scholar_imap_backlog_users: Tuple[str, ...] = field(default=(), repr=False)
    # Address -> IMAP host (`imap.gmail.com` when absent), and address -> mailbox names
    # for a host with no All Mail. Keyed by address, so never printed either.
    scholar_imap_hosts: Tuple[Tuple[str, str], ...] = field(default=(), repr=False)
    scholar_imap_mailboxes: Tuple[Tuple[str, Tuple[str, ...]], ...] = field(default=(), repr=False)
    # The Crossref title match cut-offs, overrides only: unset (None) is the title rule's own (ratio 0.92,
    # coverage 0.75), which TitleRule.from_config resolves.
    alert_title_min_ratio: Optional[float] = None
    alert_title_min_coverage: Optional[float] = None
    # Publisher hosts whose article pages the alert resolver may read for a DOI; None is the built-in list.
    alert_page_hosts: Optional[Tuple[str, ...]] = None

    def imap_host(self, address: str) -> str:
        """The account's IMAP host from `[scholar_imap_hosts]`, matched by tag; Gmail when not named."""
        tag = account_tag(address)
        return next((h for a, h in self.scholar_imap_hosts if account_tag(a) == tag), IMAP_HOSTS[0])

    def imap_mailboxes(self, address: str) -> Tuple[str, ...]:
        """The account's mailboxes from `[scholar_imap_mailboxes]`, matched by tag; () when not named."""
        tag = account_tag(address)
        return next((m for a, m in self.scholar_imap_mailboxes if account_tag(a) == tag), ())

    @property
    def related_configured(self) -> bool:
        """A model and all three thresholds: only then is `related` computed and rendered."""
        return None not in (self.embedding_model, self.embedding_revision, self.related_min_similarity,
                            self.related_min_shared_refs, self.related_min_coupling)

    @property
    def checks_configured(self) -> bool:
        """Every check threshold set: only then does `zotwise check` run."""
        return None not in (self.check_quote_threshold, self.check_title_threshold, self.check_unreadable_min_chars,
                            self.check_unreadable_max_bad_share, self.check_suspect_rows,
                            self.check_suspect_share)

    @property
    def gate_configured(self) -> bool:
        """The attachment gate's title step needs the title threshold and the unreadable rule."""
        return None not in (self.check_title_threshold, self.check_unreadable_min_chars,
                            self.check_unreadable_max_bad_share)

    @property
    def checks_path(self) -> Path:
        return self.data_dir / "checks.sqlite"

    @property
    def zotero_out_dir(self) -> Path:
        return self.data_dir / "zotero"

    @property
    def out_dir(self) -> Path:
        return self.data_dir / "out"

    @property
    def index_dir(self) -> Path:
        return self.data_dir / "index"

    @property
    def merges_path(self) -> Path:
        return self.data_dir / "concepts_merges.yaml"

    @property
    def map_path(self) -> Path:
        return self.data_dir / "concept_map.yaml"

    @property
    def map_proposal_path(self) -> Path:
        return self.data_dir / "concept_map_proposal.md"

    @property
    def refs_dir(self) -> Path:
        return self.data_dir / "refs"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.sqlite"

    @property
    def corpus_db_path(self) -> Path:
        return self.data_dir / "corpus.sqlite"

    @property
    def summaries_path(self) -> Path:
        return self.data_dir / "summaries.sqlite"

    @property
    def equations_path(self) -> Path:
        return self.data_dir / "equation_fills.sqlite"

    @property
    def embeddings_path(self) -> Path:
        return self.data_dir / "embeddings" / "embeddings.sqlite"


@overload
def _number(raw: Dict[str, Any], key: str, path: Path, kind: Type[int],
            default: Optional[int] = None) -> Optional[int]: ...
@overload
def _number(raw: Dict[str, Any], key: str, path: Path, kind: Type[float],
            default: Optional[float] = None) -> Optional[float]: ...
def _number(raw: Dict[str, Any], key: str, path: Path, kind: type,
            default: Optional[Union[int, float]] = None) -> Optional[Union[int, float]]:
    """A threshold: a number, or "" (or absent) for its default (None: not set yet). bool is not a number here."""
    value = raw.get(key, "")
    if value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind is int and isinstance(value, float)):
        raise ConfigError(f"{path}: {key} must be {'an integer' if kind is int else 'a number'} or \"\"")
    return kind(value)


def _int(raw: Dict[str, Any], key: str, path: Path, default: int, minimum: int = 1) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{path}: {key} must be an integer of at least {minimum}")
    return value


def _strings(raw: Dict[str, Any], key: str, path: Path, default: Tuple[str, ...]) -> Tuple[str, ...]:
    value = raw.get(key, list(default))
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ConfigError(f"{path}: {key} must be a list of non-empty strings")
    return tuple(value)


def _settings(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """The ingest and render keys, checked, with their defaults."""
    effort = raw.get("effort", DEFAULT_EFFORT)
    if effort not in EFFORTS:
        raise ConfigError(f"{path}: effort {effort!r} unknown; allowed: {', '.join(EFFORTS)}")
    tag = raw.get("extract_tag", "extract")
    if not isinstance(tag, str) or not tag.strip():
        raise ConfigError(f"{path}: extract_tag must be a non-empty string")
    unmatched_share = raw.get("unmatched_signal_share", 0.4)
    if isinstance(unmatched_share, bool) or not isinstance(unmatched_share, (int, float)) or not 0 < unmatched_share <= 1:
        raise ConfigError(f"{path}: unmatched_signal_share must be a number above 0 and at most 1")
    folders = {}
    for key, default in (("paper_dir", PAPER_DIR), ("hub_dir", HUB_DIR), ("briefing_concepts_dir", BRIEFING_CONCEPTS_DIR),
                         ("hub_sparse_dir", None)):
        if default is None and key not in raw:
            # Unset means HUB_DIR/Sparse, so a moved hub_dir keeps its sparse folder inside it.
            continue
        value = raw.get(key, str(default))
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: {key} must be a non-empty string")
        folders[key] = value
    answers = raw.get("answers_dir", str(ANSWERS_DIR))
    if not isinstance(answers, str) or not answers.strip():
        raise ConfigError(f"{path}: answers_dir must be a non-empty string")
    runs = raw.get("runs_dir", str(RUNS_DIR))
    if not isinstance(runs, str) or not runs.strip():
        raise ConfigError(f"{path}: runs_dir must be a non-empty string")
    try:
        weekly = parse_weekly_run(raw.get("weekly_run"), path)
    except WeeklyRunError as exc:
        raise ConfigError(str(exc)) from None
    try:
        discovery_run = parse_discovery_run(raw.get("discovery_run"), weekly, path)
    except DiscoveryRunError as exc:
        raise ConfigError(str(exc)) from None
    c_model = raw.get("consolidate_model", DEFAULT_CONSOLIDATE_MODEL)
    if not isinstance(c_model, str) or not c_model.strip():
        raise ConfigError(f"{path}: consolidate_model must be a non-empty string")
    c_effort = raw.get("consolidate_effort", DEFAULT_EFFORT)
    if c_effort not in EFFORTS:
        raise ConfigError(f"{path}: consolidate_effort {c_effort!r} unknown; allowed: {', '.join(EFFORTS)}")
    s_model = raw.get("summary_model", DEFAULT_CONSOLIDATE_MODEL)
    if not isinstance(s_model, str) or not s_model.strip():
        raise ConfigError(f"{path}: summary_model must be a non-empty string")
    s_effort = raw.get("summary_effort", DEFAULT_EFFORT)
    if s_effort not in EFFORTS:
        raise ConfigError(f"{path}: summary_effort {s_effort!r} unknown; allowed: {', '.join(EFFORTS)}")
    e_model = raw.get("equations_model", DEFAULT_CONSOLIDATE_MODEL)
    if not isinstance(e_model, str) or not e_model.strip():
        raise ConfigError(f"{path}: equations_model must be a non-empty string")
    e_effort = raw.get("equations_effort", DEFAULT_EFFORT)
    if e_effort not in EFFORTS:
        raise ConfigError(f"{path}: equations_effort {e_effort!r} unknown; allowed: {', '.join(EFFORTS)}")
    s_min = _int(raw, "summary_min_papers", path, 3)
    long_min = _int(raw, "explainer_long_min_papers", path, 5)
    if long_min < s_min:
        raise ConfigError(f"{path}: explainer_long_min_papers must be at least summary_min_papers")
    try:
        # The sparse hub folder takes concepts below summary_min_papers, so the folder split
        # matches the summary split.
        layout = check_layout(folders["paper_dir"], folders["hub_dir"], folders["briefing_concepts_dir"],
                              folders.get("hub_sparse_dir"), s_min)
        answers_dir = check_answers_dir(answers, layout)
        runs_dir = check_runs_dir(runs, layout, answers_dir)
        discovery_dir = check_discovery_dir(_text(raw, "discovery_dir", path, str(DISCOVERY_DIR)), layout,
                                            answers_dir, runs_dir)
        map_dir = check_map_dir(_text(raw, "map_dir", path, str(MAP_DIR)), layout,
                                (("answers_dir", answers_dir), ("runs_dir", runs_dir), ("discovery_dir", discovery_dir)))
    except LayoutError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    m_model = raw.get("map_model", DEFAULT_CONSOLIDATE_MODEL)
    if not isinstance(m_model, str) or not m_model.strip():
        raise ConfigError(f"{path}: map_model must be a non-empty string")
    m_effort = raw.get("map_effort", DEFAULT_EFFORT)
    if m_effort not in EFFORTS:
        raise ConfigError(f"{path}: map_effort {m_effort!r} unknown; allowed: {', '.join(EFFORTS)}")
    place_share = raw.get("map_place_min_share", 0.4)
    if isinstance(place_share, bool) or not isinstance(place_share, (int, float)) or not 0 <= place_share <= 1:
        raise ConfigError(f"{path}: map_place_min_share must be a number from 0 to 1")
    place_sim = raw.get("map_place_min_similarity", DEFAULT_MAP_MIN_SIMILARITY)
    if isinstance(place_sim, bool) or not isinstance(place_sim, (int, float)) or not 0 <= place_sim <= 1:
        raise ConfigError(f"{path}: map_place_min_similarity must be a number from 0 to 1")
    return dict(effort=effort, effort_missing="effort" not in raw,
                map_dir=map_dir, map_place_min_share=float(place_share),
                map_place_min_similarity=float(place_sim), map_model=m_model, map_effort=m_effort,
                consolidate_model=c_model, consolidate_effort=c_effort,
                summary_min_papers=s_min, explainer_long_min_papers=long_min,
                summary_refresh_min_added=_int(raw, "summary_refresh_min_added", path, 2),
                summary_model=s_model, summary_effort=s_effort, equations_model=e_model, equations_effort=e_effort,
                ingest_limit=_int(raw, "ingest_limit", path, 5),
                item_types=_strings(raw, "item_types", path, DEFAULT_ITEM_TYPES), extract_tag=tag,
                scope_collections=_strings(raw, "scope_collections", path, ()),
                openalex_refetch_days=_int(raw, "openalex_refetch_days", path, 180),
                crossref_retry_days=_int(raw, "crossref_retry_days", path, 90),
                unmatched_signal_share=float(unmatched_share),
                unmatched_signal_min=_int(raw, "unmatched_signal_min", path, 5),
                related_max=_int(raw, "related_max", path, 5),
                related_top_content=_int(raw, "related_top_content", path, 10), layout=layout,
                answers_dir=answers_dir, runs_dir=runs_dir, weekly_run=weekly, discovery_run=discovery_run,
                discovery_feeds=_feeds(raw, path),
                discovery_overlap_days=_int(raw, "discovery_overlap_days", path, 7, minimum=0),
                discovery_cuts=_cuts(raw, path), discovery_dir=discovery_dir,
                discovery_reference_collections=_strings(raw, "discovery_reference_collections", path, ()),
                discovery_bulk_import_warn=_int(raw, "discovery_bulk_import_warn", path, 50, minimum=0),
                discovery_note_top_not=_int(raw, "discovery_note_top_not", path, 20, minimum=0),
                discovery_add_collection=_optional_text(raw, "discovery_add_collection", path, "zotwise discovery"),
                discovery_collect_nightly=_flag(raw, "discovery_collect_nightly", path, True),
                discovery_collect_time=_clock(raw, "discovery_collect_time", path, "02:30"),
                discovery_collect_wait_hours=_int(raw, "discovery_collect_wait_hours", path, 12, minimum=0),
                explore_years=_int(raw, "explore_years", path, 2),
                explore_classics_line=_int(raw, "explore_classics_line", path, 1000),
                explore_max_papers=_int(raw, "explore_max_papers", path, 3000),
                preprint_recheck_days=_int(raw, "preprint_recheck_days", path, 30),
                preprint_recheck_per_run=_int(raw, "preprint_recheck_per_run", path, 500, minimum=0),
                preprint_recheck_years=_int(raw, "preprint_recheck_years", path, 3),
                discovery_slim_after_days=_int(raw, "discovery_slim_after_days", path, 183, minimum=0),
                alerts_raw_keep_days=_int(raw, "alerts_raw_keep_days", path, 30, minimum=0),
                discovery_learned=_choice(raw, "discovery_learned", path, DISCOVERY_LEARNED, "auto"),
                discovery_learned_model=_choice(raw, "discovery_learned_model", path, DISCOVERY_LEARNED_MODELS,
                                                "logistic"),
                topic_exclude=_topic_exclude(raw, path), **_triage(raw, path), **_scholar_imap(raw, path))


def account_tag(address: str) -> str:
    """The account tag: the first 8 hex digits of the sha256 of the lower-case, stripped address.

    Used in message ids, cache paths and output, so no address is written anywhere but config.toml.
    """
    return hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()[:8]


def _scholar_imap(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """The alerts account, and backlog-only accounts that may not repeat it."""
    user = raw.get("scholar_imap_user", "")
    if not isinstance(user, str):
        raise ConfigError(f"{path}: scholar_imap_user must be a string")
    user = user.strip()
    backlog = raw.get("scholar_imap_backlog_users", [])
    if not isinstance(backlog, list) or not all(isinstance(x, str) and x.strip() for x in backlog):
        raise ConfigError(f"{path}: scholar_imap_backlog_users must be a list of non-empty strings")
    users = tuple(dict.fromkeys(x.strip() for x in backlog))
    # Compared by tag (lower case, stripped), so the same account written twice is caught; the error never
    # shows the address.
    if user and account_tag(user) in {account_tag(x) for x in users}:
        raise ConfigError(f"{path}: scholar_imap_backlog_users may not repeat scholar_imap_user")
    known = {account_tag(x) for x in (user, *users) if x}
    cutoffs: Dict[str, Optional[float]] = {}
    for key in ("alert_title_min_ratio", "alert_title_min_coverage"):
        value = raw.get(key)
        if value is None:
            cutoffs[key] = None         # the title rule's default
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ConfigError(f"{path}: {key} must be a number from 0 to 1")
        cutoffs[key] = float(value)
    if "alert_title_rule" in raw:
        # There is one title rule now; an old config keeps loading, told once that the line can go.
        _warn_once(("alert_title_rule in config.toml is gone and ignored: there is one title rule now; "
                    "delete the line",))
    hosts = raw.get("alert_page_hosts")
    if hosts is not None and (not isinstance(hosts, list) or not all(isinstance(h, str) and h.strip() for h in hosts)):
        raise ConfigError(f"{path}: alert_page_hosts must be a list of host names")
    page_hosts = None if hosts is None else tuple(h.strip().lower().removeprefix("www.") for h in hosts)
    return dict(**cutoffs, alert_page_hosts=page_hosts, scholar_imap_user=user, scholar_imap_backlog_users=users,
                scholar_imap_hosts=_imap_hosts(raw, path, known), scholar_imap_mailboxes=_imap_mailboxes(raw, path, known))


def _imap_table(raw: Dict[str, Any], key: str, path: Path, known: set) -> Dict[str, Any]:
    """A `[scholar_imap_*]` table: address keys, each one of the configured accounts (errors name no address)."""
    table = raw.get(key, {})
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: {key} must be a table of address = value")
    for address in table:
        if not address.strip() or account_tag(address) not in known:
            raise ConfigError(f"{path}: [{key}] names an address that is not in scholar_imap_user or "
                              f"scholar_imap_backlog_users (account {account_tag(address)})")
    return table


def _imap_hosts(raw: Dict[str, Any], path: Path, known: set) -> Tuple[Tuple[str, str], ...]:
    table = _imap_table(raw, "scholar_imap_hosts", path, known)
    out = []
    for address, host in table.items():
        if not isinstance(host, str) or host.strip().lower() not in IMAP_HOSTS:
            raise ConfigError(f"{path}: [scholar_imap_hosts] account {account_tag(address)}: the host must be one "
                              f"of {', '.join(IMAP_HOSTS)}")
        out.append((address.strip(), host.strip().lower()))
    return tuple(out)


def _imap_mailboxes(raw: Dict[str, Any], path: Path, known: set) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    table = _imap_table(raw, "scholar_imap_mailboxes", path, known)
    out = []
    for address, boxes in table.items():
        if not isinstance(boxes, list) or not boxes or not all(isinstance(b, str) and b.strip() for b in boxes):
            raise ConfigError(f"{path}: [scholar_imap_mailboxes] account {account_tag(address)}: a non-empty list "
                              "of mailbox names")
        out.append((address.strip(), tuple(dict.fromkeys(b.strip() for b in boxes))))
    return tuple(out)


def _optional_text(raw: Dict[str, Any], key: str, path: Path, default: str) -> str:
    """A string that may be empty (empty turns its feature off); surrounding spaces dropped."""
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{path}: {key} must be a string")
    return value.strip()


def _text(raw: Dict[str, Any], key: str, path: Path, default: str) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: {key} must be a non-empty string")
    return value


def _marker(raw: Dict[str, Any], path: Path) -> str:
    """`docling_page_marker`: empty, or a regex with exactly one group (the page number)."""
    value = raw.get("docling_page_marker", "")
    if not isinstance(value, str):
        raise ConfigError(f"{path}: docling_page_marker must be a string")
    if value:
        try:
            groups = re.compile(value).groups
        except re.error as exc:
            raise ConfigError(f"{path}: docling_page_marker is not a regex: {exc}") from None
        if groups != 1:
            raise ConfigError(f"{path}: docling_page_marker needs exactly one group (the page number)")
    return value


def _extract_input(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """The extraction input: the mode and the two skill folders (relative to the repo root)."""
    out: Dict[str, Any] = {"extract_input": _choice(raw, "extract_input", path, EXTRACT_INPUTS, "pdf")}
    for key in ("extract_md_skill_dir", "extract_mixed_skill_dir"):
        value = raw.get(key, "")
        if not isinstance(value, str):
            raise ConfigError(f"{path}: {key} must be a string (a folder path)")
        out[key] = _path(value, path) if value.strip() else None
    return out


def _choice(raw: Dict[str, Any], key: str, path: Path, allowed: Tuple[str, ...], default: str) -> str:
    value = raw.get(key, default)
    if value not in allowed:
        raise ConfigError(f"{path}: {key} {value!r} unknown; allowed: {', '.join(allowed)}")
    return value


def _triage(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """Triage settings: route, fallback, model, effort and the Batch API cap in US dollars."""
    cap = raw.get("api_usd_cap_per_run", DEFAULT_API_USD_CAP)
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 0:
        raise ConfigError(f"{path}: api_usd_cap_per_run must be a number of at least 0")
    model = _text(raw, "triage_model", path, DEFAULT_TRIAGE_MODEL)
    effort = _choice(raw, "triage_effort", path, EFFORTS, DEFAULT_TRIAGE_EFFORT)
    refusals = _model_efforts(raw, "triage_refusal_models", path, DEFAULT_TRIAGE_REFUSAL_MODELS)
    # The refusal walk skips the main model at its own effort, so that entry would only be refused again; another
    # effort of the same model is a real second try.
    if (model, effort) in refusals:
        raise ConfigError(f"{path}: triage_refusal_models names {model}:{effort}, the step's own model and effort; "
                          f"list only other models (or efforts)")
    return dict(triage_mode=_choice(raw, "triage_mode", path, TRIAGE_ROUTES, "subscription"),
                triage_fallback=_choice(raw, "triage_fallback", path, TRIAGE_FALLBACKS, "none"),
                triage_model=model, triage_effort=effort, triage_refusal_models=refusals,
                api_usd_cap_per_run=float(cap), anthropic_key_expires=_date(raw, "anthropic_key_expires", path),
                triage_interests_file=_optional_path(raw, "triage_interests_file", path))


def _optional_path(raw: Dict[str, Any], key: str, path: Path) -> Optional[Path]:
    """A path key: empty or absent is None (not set)."""
    value = raw.get(key, "")
    if not isinstance(value, str):
        raise ConfigError(f"{path}: {key} must be a string")
    return _path(value.strip(), path) if value.strip() else None


def _model_efforts(raw: Dict[str, Any], key: str, path: Path,
                   default: Tuple[str, ...]) -> Tuple[Tuple[str, str], ...]:
    """A list of "MODEL:EFFORT" strings as (model, effort) pairs, in order; an empty list is allowed."""
    try:
        return model_efforts(raw, key, path, EFFORTS, default)
    except RunKeyError as exc:
        raise ConfigError(str(exc)) from None


def _topic_exclude(raw: Dict[str, Any], path: Path) -> Tuple[str, ...]:
    """OpenAlex topic IDs as the topic list stores them (T10799); a full https://openalex.org/T10799 is shortened."""
    ids = [x.strip().rstrip("/").rsplit("/", 1)[-1] for x in _strings(raw, "topic_exclude", path, DEFAULT_TOPIC_EXCLUDE)]
    bad = [x for x in ids if not (x[:1] == "T" and x[1:].isdigit())]
    if bad:
        raise ConfigError(f"{path}: topic_exclude: {bad[0]!r} is not an OpenAlex topic ID such as \"T10799\"")
    return tuple(dict.fromkeys(ids))


def _date(raw: Dict[str, Any], key: str, path: Path) -> Optional[date]:
    """A TOML date (2026-12-22) or an ISO date string ("2026-12-22"); absent or empty: None."""
    value = raw.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, date) and not hasattr(value, "hour"):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    raise ConfigError(f"{path}: {key} must be a date such as \"2026-12-22\"")


def _feeds(raw: Dict[str, Any], path: Path) -> Tuple[str, ...]:
    feeds = _strings(raw, "discovery_feeds", path, DISCOVERY_FEEDS)
    unknown = [f for f in feeds if f not in DISCOVERY_FEEDS]
    if unknown:
        raise ConfigError(f"{path}: discovery_feeds: unknown feed {unknown[0]!r}; "
                          f"the feeds are {', '.join(DISCOVERY_FEEDS)}")
    return feeds


def _cuts(raw: Dict[str, Any], path: Path) -> Tuple[str, ...]:
    cuts = _strings(raw, "discovery_cuts", path, ())
    unknown = [c for c in cuts if c not in DISCOVERY_CUTS]
    if unknown:
        raise ConfigError(f"{path}: discovery_cuts: unknown cut {unknown[0]!r}; "
                          f"the cuts are {', '.join(DISCOVERY_CUTS)}")
    return tuple(dict.fromkeys(cuts))


def _path(value: str, config_path: Path) -> Path:
    """A configured path; a relative one is relative to the repo root (where config.toml sits), never
    to the shell's working directory, so every command sees the same folders."""
    p = Path(value).expanduser()
    return p if p.is_absolute() else config_path.parent / p


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Read config.toml.

    Raises:
        ConfigError: When the file is missing, is not valid TOML, or lacks a key.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"{path} not found: copy config.example.toml to config.toml and set its paths") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} unreadable: {exc}") from None
    return config_from_text(text, path)


def config_from_text(text: str, path: Path = CONFIG_PATH) -> Config:
    """A config from its text, as if read from `path` (relative folders are read against its folder, and messages
    name it), with nothing written: `config set` checks a change in memory, since config.toml holds keys.

    Raises:
        ConfigError: When the text is not valid TOML, or lacks a key.
    """
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} unreadable: {exc}") from None
    unknown = sorted(set(raw) - KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"{path}: unknown key(s) {', '.join(unknown)}; the keys are those of config.example.toml")
    missing = [k for k in ("vault_root", "data_dir") if not isinstance(raw.get(k), str) or not raw[k].strip()]
    if missing:
        raise ConfigError(f"{path}: missing, empty or non-string key(s): {', '.join(missing)}")
    data_dir = _path(raw["data_dir"], path)
    for key in ("zotero_api", "zotero_data_dir", "model", "crossref_mailto", "arxiv_mailto", "hf_token", "embedding_model",
                "embedding_revision", "openalex_api_key", "s2_api_key"):
        if key in raw and not isinstance(raw[key], str):
            raise ConfigError(f"{path}: {key} must be a string")
    # Left out, ingest says the model is unset when it starts; set but empty is refused here, at load.
    if "model" in raw and not raw["model"].strip():
        raise ConfigError(f"{path}: model must be a non-empty string (the extraction model, e.g. claude-opus-5-5)")
    priority = raw.get("priority_collections", [])
    if not isinstance(priority, list) or not all(isinstance(x, str) for x in priority):
        raise ConfigError(f"{path}: priority_collections must be a list of collection names")
    zotero_dir = raw.get("zotero_data_dir")
    settings = _settings(raw, path)
    try:
        usage = parse_usage(raw, path)
    except UsageError as exc:
        raise ConfigError(str(exc)) from None
    _warn_once(usage.warnings)
    try:
        control = parse_control(raw.get("control"), path)
    except ControlError as exc:
        raise ConfigError(str(exc)) from None
    # A run started without Batch API permission reads every route as the subscription (subscription_only.py).
    return subscription_only.apply(Config(vault_root=_path(raw["vault_root"], path), data_dir=data_dir,
                  zotero_api=raw.get("zotero_api"),
                  zotero_data_dir=_path(zotero_dir, path) if zotero_dir else None,
                  model=raw.get("model"), priority_collections=tuple(priority),
                  crossref_mailto=raw.get("crossref_mailto") or None,
                  arxiv_mailto=raw.get("arxiv_mailto") or None,
                  hf_token=raw.get("hf_token") or None,
                  openalex_api_key=raw.get("openalex_api_key") or None,
                  s2_api_key=raw.get("s2_api_key") or None,
                  embedding_model=raw.get("embedding_model") or None,
                  embedding_revision=raw.get("embedding_revision") or None,
                  related_min_similarity=_number(raw, "related_min_similarity", path, float),
                  related_min_shared_refs=_number(raw, "related_min_shared_refs", path, int),
                  related_min_coupling=_number(raw, "related_min_coupling", path, float),
                  check_quote_threshold=_number(raw, "check_quote_threshold", path, float,
                                              DEFAULT_CHECK_QUOTE_THRESHOLD),
                  check_title_threshold=_number(raw, "check_title_threshold", path, float,
                                              DEFAULT_CHECK_TITLE_THRESHOLD),
                  check_unreadable_min_chars=_number(raw, "check_unreadable_min_chars", path, int,
                                              DEFAULT_CHECK_UNREADABLE_MIN_CHARS),
                  check_unreadable_max_bad_share=_number(raw, "check_unreadable_max_bad_share", path, float,
                                              DEFAULT_CHECK_UNREADABLE_MAX_BAD_SHARE),
                  check_suspect_rows=_number(raw, "check_suspect_rows", path, int, DEFAULT_CHECK_SUSPECT_ROWS),
                  check_suspect_share=_number(raw, "check_suspect_share", path, float,
                                              DEFAULT_CHECK_SUSPECT_SHARE),
                  check_known_bad=_strings(raw, "check_known_bad", path, ()),
                  docling_page_marker=_marker(raw, path), keep_full_transcripts=_keep_full(raw, path),
                  logs_warn_gb=_positive(raw, "logs_warn_gb", path, 2.0),
                  **_extract_input(raw, path), **_ask(raw, path),
                  **_runs(raw, path), usage=usage, control=control, **settings,
                  **_refusals(raw, path, raw.get("model"), settings)))


def _positive(raw: Dict[str, Any], key: str, path: Path, default: float) -> float:
    """A number above zero; absent is the default."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f"{path}: {key} must be a number above 0")
    return float(value)


def _flag(raw: Dict[str, Any], key: str, path: Path, default: bool) -> bool:
    """true or false; absent is the default."""
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{path}: {key} must be true or false")
    return value


_CLOCK = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _clock(raw: Dict[str, Any], key: str, path: Path, default: str) -> str:
    """A time of day, HH:MM 24-hour, given back zero-padded."""
    value = raw.get(key, default)
    found = _CLOCK.match(value.strip()) if isinstance(value, str) else None
    if found is None:
        raise ConfigError(f"{path}: {key} {value!r} must be HH:MM, 24-hour (e.g. \"02:30\")")
    return f"{int(found.group(1)):02d}:{found.group(2)}"


def _keep_full(raw: Dict[str, Any], path: Path) -> bool:
    """`keep_full_transcripts`: true or false; absent is false."""
    value = raw.get("keep_full_transcripts", False)
    if not isinstance(value, bool):
        raise ConfigError(f"{path}: keep_full_transcripts must be true or false")
    return value


def _ask(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """The ask eval keys. Empty or absent is None (not set)."""
    out: Dict[str, Any] = {}
    for key in ("ask_eval_file", "ask_skill_dir", "ask_model", "ask_effort"):
        value = raw.get(key, "")
        if not isinstance(value, str):
            raise ConfigError(f"{path}: {key} must be a string")
        out[key] = value.strip() or None
    if out["ask_effort"] is not None and out["ask_effort"] not in EFFORTS:
        raise ConfigError(f"{path}: ask_effort {out['ask_effort']!r} unknown; allowed: {', '.join(EFFORTS)}")
    for key in ("ask_eval_file", "ask_skill_dir"):
        if out[key] is not None:
            out[key] = _path(out[key], path)
    return out


# Warnings already printed by this process: commands load config.toml more than once, and each old key is named once.
_WARNED: set = set()


def _warn_once(warnings: Tuple[str, ...]) -> None:
    """One line per old usage key on stderr, whatever --verbose says, so it is seen and moved."""
    for text in warnings:
        if text not in _WARNED:
            _WARNED.add(text)
            print(f"warning: {text}", file=sys.stderr)


def _refusals(raw: Dict[str, Any], path: Path, model: Optional[str], s: Dict[str, Any]) -> Dict[str, Any]:
    """Each step's refusal fallback list, checked against that step's own model and effort."""
    mains = {"extract_refusal_models": (model, s["effort"]),
             "summary_refusal_models": (s["summary_model"], s["summary_effort"]),
             "equations_refusal_models": (s["equations_model"], s["equations_effort"]),
             "consolidate_refusal_models": (s["consolidate_model"], s["consolidate_effort"]),
             "map_refusal_models": (s["map_model"], s["map_effort"])}
    try:
        return refusal_lists(raw, path, EFFORTS, mains)
    except RunKeyError as exc:
        raise ConfigError(str(exc)) from None


def _runs(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    if (retired := retired_warning(raw, path)) is not None:
        _warn_once((retired,))
    try:
        return run_keys(raw, path)
    except RunKeyError as exc:
        raise ConfigError(str(exc)) from None
