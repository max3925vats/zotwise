"""`zotwise related compare`: both candidate models' neighbour lists side by side, to choose one.

Embeds every extracted paper's profile with both candidates, whatever config.toml says, and writes
<data_dir>/related_compare.md: for each paper, its top 5 by each model side by side, with the similarity
and the shared-reference count beside each. No thresholds and no exclusions beyond the paper itself:
the lists are for marking by hand, and the choice of model and thresholds follows from that. A listed
paper that P cites or that cites P is marked `(cites)` or `(cited by)`, since Related would exclude it.
"""

import logging
import sys
from dataclasses import dataclass
from typing import AbstractSet, Callable, Dict, FrozenSet, List, Optional, Sequence, TextIO, Tuple

from ..cli_args import no_options, subcommand
from ..console import alert, run_console, run_id_for, say
from ..config import Config, ConfigError, load_config
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from ..render.citations import CitationContext, corpus_bibs, paper_label
from ..render.corpus import newest_per_key
from ..render.errors import RenderError
from ..render.zotero_meta import Snapshot, load_snapshot, paper_view
from . import cache
from .embeddings import CANDIDATES, Candidate, Download, Embedder, cache_revision, load_candidate
from .profile import corpus_profiles
from .select import coupling, similarity_table, top_by_similarity
from .step import embed_profiles

logger = logging.getLogger(__name__)
REPORT_NAME = "related_compare.md"
TOP = 5
# (candidate, hf_token) -> (embedder, download, load seconds). Tests pass a fake.
Loader = Callable[[Candidate, Optional[str]], Tuple[Embedder, Download, float]]


@dataclass(frozen=True)
class ModelRun:
    candidate: Candidate
    download: Download
    load_seconds: float
    embed_seconds: float
    embedded: int
    cached: int
    top: Dict[str, List[Tuple[str, float]]]
    cut: int = 0             # profiles longer than the model's input limit
    cut_tokens: int = 0      # tokens cut from them, in all
    longest: int = 0         # the longest profile, in tokens


def _run_model(c: Candidate, profiles: Dict[str, str], cfg: Config, loader: Loader) -> ModelRun:
    loaded: Dict[str, Tuple[Embedder, Download, float]] = {}

    def factory(model: str, revision: str, token: Optional[str]) -> Embedder:
        loaded["x"] = loader(c, token)
        return loaded["x"][0]

    stats = embed_profiles(profiles, c.model, c.revision, cfg.embeddings_path, cfg.hf_token, factory)
    if "x" not in loaded:
        # Everything was cached: still fetch (or find) the files, so size and revision are reported.
        loaded["x"] = loader(c, cfg.hf_token)
    shas = {k: cache.profile_sha(t) for k, t in profiles.items()}
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        by_sha = cache.get_many(conn, c.model, cache_revision(c.model, c.revision), shas.values())
    finally:
        if conn is not None:
            conn.close()
    sims = similarity_table({k: by_sha[s] for k, s in shas.items() if s in by_sha})
    embedder, got, load_seconds = loaded["x"]
    # Every profile is measured, cached or not: the report says how many the model cuts, and by how much.
    lengths = [embedder.tokens(t) for t in profiles.values()] if hasattr(embedder, "tokens") else []
    limit = getattr(embedder, "max_tokens", None)
    over = [n - limit for n in lengths if limit is not None and n > limit]
    return ModelRun(c, got, load_seconds, stats.seconds, stats.embedded, stats.cached,
                    {k: top_by_similarity(v, TOP) for k, v in sims.items()}, len(over), sum(over),
                    max(lengths, default=0))


def _reference_lists(cfg: Config) -> Dict[str, FrozenSet[str]]:
    from ..refs.cache import OPENALEX_NAME, open_cache_readonly
    from ..refs.graph import load_works
    oa = open_cache_readonly(cfg.refs_dir / OPENALEX_NAME)
    try:
        return {k: frozenset(w.refs) for k, w in load_works(oa).items() if w.has_list and w.refs}
    finally:
        if oa is not None:
            oa.close()


def _citation_pairs(cfg: Config) -> FrozenSet[Tuple[str, str]]:
    """(citing, cited) inside the library, either layer of the citations table; empty before any resolution."""
    from ..refs.graph import load_view
    view = load_view(cfg.state_path, cfg.refs_dir)
    if view is None:
        return frozenset()
    return frozenset((c.citing_key, cited) for cited, citers in view.cited_by.items() for c in citers)


def _marks(cites: AbstractSet[Tuple[str, str]], p: str, other: str) -> str:
    """` (cites)` when P cites the listed paper, ` (cited by)` when it cites P; both when both hold."""
    marks = [m for m, pair in (("cites", (p, other)), ("cited by", (other, p))) if pair in cites]
    return "".join(f" ({m})" for m in marks)


def _who(ctx: CitationContext, snapshot: Snapshot, key: str) -> str:
    title = " ".join(str(paper_view(key, {"bib": ctx.bibs.get(key) or {}}, snapshot).bib.get("title") or "").split())
    short = title if len(title) <= 70 else title[:67].rstrip() + "..."
    return f"{paper_label(ctx, key)}: {short} ({key})".replace("|", "/")


def _shared(refs: Dict[str, FrozenSet[str]], a: str, b: str) -> str:
    if a not in refs or b not in refs:
        return "n/a"
    return str(coupling(refs[a], refs[b])[0])


def _model_line(r: ModelRun) -> str:
    c, d = r.candidate, r.download
    adapter = f" + adapter {c.adapter}@{c.adapter_revision}" if c.adapter else ""
    fetched = "already cached" if d.cached else f"downloaded in {d.seconds}s"
    cut = (f"; {r.cut} profiles longer than the input limit, {r.cut_tokens} tokens cut in all, longest {r.longest}"
           if r.cut else f"; no profile cut (longest {r.longest} tokens)" if r.longest else "")
    return (f"- {c.model}@{c.revision}{adapter}: {d.bytes / 1e6:.0f} MB, {fetched}; loaded in {r.load_seconds}s; "
            f"{r.embedded} profiles embedded in {r.embed_seconds}s, {r.cached} from the cache{cut}")


def render_report(runs: Sequence[ModelRun], keys: Sequence[str], snapshot: Snapshot,
                  refs: Dict[str, FrozenSet[str]], cites: AbstractSet[Tuple[str, str]] = frozenset(),
                  bibs: Optional[Dict[str, Dict]] = None) -> str:
    ctx = CitationContext(None, {}, snapshot, bibs or {})
    names = [r.candidate.model for r in runs]
    lines = ["# Related works: model comparison", "",
             f"Top {TOP} by cosine similarity of the paper profiles, for each of {len(keys)} extracted papers. "
             "No thresholds, no exclusions except the paper itself. Shared = OpenAlex references in common "
             "(n/a when either paper has no OpenAlex list). (cites) and (cited by): the heading paper cites the "
             "listed one, or the listed one cites it; Related excludes these.", "", "## Models", "",
             *(_model_line(r) for r in runs), ""]
    head = " | ".join(f"{n} | sim | shared" for n in names)
    for key in sorted(keys, key=lambda k: _who(ctx, snapshot, k)):
        lines += [f"## {_who(ctx, snapshot, key)}", "", f"| # | {head} |",
                  "|---|" + "---|---|---|" * len(runs)]
        for i in range(TOP):
            cells = []
            for r in runs:
                top = r.top.get(key, [])
                if i < len(top):
                    other, sim = top[i]
                    cells += [_who(ctx, snapshot, other) + _marks(cites, key, other), f"{sim:.3f}",
                              _shared(refs, key, other)]
                else:
                    cells += ["", "", ""]
            lines.append(f"| {i + 1} | " + " | ".join(cells) + " |")
        lines.append("")
    return "\n".join(lines)


def run_compare(cfg: Config, out: TextIO, loader: Loader = load_candidate) -> int:
    snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
    paths = newest_per_key(cfg.out_dir)
    profiles = corpus_profiles(paths, snapshot)
    runs = []
    say(f"related compare: {len(profiles)} profiles, {len(CANDIDATES)} models", out)
    for c in CANDIDATES.values():
        say(f"embedding {len(profiles)} profiles with {c.model}@{c.revision[:8]}", out)
        runs.append(_run_model(c, profiles, cfg, loader))
        say(_model_line(runs[-1]), out)
    path = cfg.data_dir / REPORT_NAME
    path.write_text(render_report(runs, sorted(profiles), snapshot, _reference_lists(cfg),
                                  _citation_pairs(cfg), corpus_bibs(paths)), encoding="utf-8")
    say(f"Wrote {path}", out)
    return 0


def related_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    subcommand("zotwise related", "related works: compare the embedding candidates", ("compare",), argv,
               ["zotwise related compare"])
    no_options("zotwise related compare", "both embedding candidates side by side (network for a model not "
               "downloaded yet)", argv[1:])
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    with run_console(cfg.data_dir, run_id_for("related-compare"), out):
        try:
            # It writes the embedding cache, which the ingest embedding step also writes.
            with locks(cfg.data_dir, (LIBRARY,), "related compare"):
                return run_compare(cfg, out)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK
        except RenderError as exc:
            alert(str(exc), out)
            return 1
        except Exception as exc:  # RD-9: a download, model or file failure ends in one line, not a traceback
            alert(f"related compare failed: {type(exc).__name__}: {exc}", out)
            return 1

