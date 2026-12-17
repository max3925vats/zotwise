"""`zotwise db build` and `zotwise db status`.

    zotwise db build     # the build alone, from the current index files and caches; takes the library lock
    zotwise db status    # schema version, build time, rows per table, fingerprint match
"""

import logging
import sqlite3
import sys
from typing import List, Optional, TextIO, Tuple

from ..cli_args import no_options, subcommand
from ..console import alert, progress, run_console, run_id_for, say, verbose_now
from ..config import Config, ConfigError, load_config
from ..eligibility import split
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from ..refs.graph import RefsView, load_view
from ..render.corpus import newest_per_key
from ..render.errors import RenderError
from ..render.zotero_meta import Snapshot, load_snapshot
from .build import build_database, skipped_records
from .schema import COLUMNS, SCHEMA_VERSION

logger = logging.getLogger(__name__)


def current_fingerprint(cfg: Config, loaded: Optional[Tuple[Snapshot, Optional[RefsView]]] = None) -> str:
    """The corpus fingerprint now. A caller that has already loaded the snapshot and the reference view (None
    before any resolution) passes them, since each load reads a whole store; otherwise they are loaded here
    (load_snapshot does the checks)."""
    from ..ingest.render_step import fingerprint_for   # ingest imports db; imported here to keep db standalone
    if loaded is None:
        loaded = (load_snapshot(cfg.zotero_out_dir / "inventory.json"), load_view(cfg.state_path, cfg.refs_dir))
    snapshot, view = loaded
    # The snapshot as inventory.json shapes it.
    return fingerprint_for(cfg, {"items": list(snapshot.values())}, view)


def run_build(cfg: Config, out: TextIO) -> int:
    # The shared run output: a header, a spinner while it builds, a short summary, the log path.
    with run_console(cfg.data_dir, run_id_for("db-build"), out):
        say(f"db build: {cfg.corpus_db_path}", out)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            with locks(cfg.data_dir, (LIBRARY,), "db build"), progress(None, "corpus database"):
                snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
                view = load_view(cfg.state_path, cfg.refs_dir)
                corpus, held = split(newest_per_key(cfg.out_dir), snapshot, cfg.state_path)
                result = build_database(cfg, snapshot, corpus, cfg.index_dir, view, current_fingerprint(cfg, (snapshot, view)), held)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK
        except RenderError as exc:
            alert(str(exc), out)
            return 1
        say(f"Corpus database {cfg.corpus_db_path}: {result.line()}", out)
        return 0 if result.ok else 1


def _match_words(matches: Optional[bool], skipped: List[str]) -> str:
    """Whether the database is current. A build that skipped records stores no fingerprint, and every rebuild skips
    the same broken JSONs again, so that case names them instead of promising that a rebuild fixes it. The names
    are the last build's: a JSON fixed since still reads here until the next build, which every ingest tries."""
    if skipped:
        shown = ", ".join(skipped[:5]) + (f", +{len(skipped) - 5} more" if len(skipped) > 5 else "")
        return (f"incomplete: {len(skipped)} records skipped ({shown}) at the last build; fix or remove those JSONs, "
                "and the next ingest or `zotwise db build` builds it again")
    return {True: "yes", False: "no (rebuilt by the next render or `zotwise db build`)",
            None: "unknown (no Zotero snapshot)"}[matches]


def run_status(cfg: Config, out: TextIO) -> int:
    path = cfg.corpus_db_path
    if not path.exists():
        out.write(f"No corpus database yet ({path}): run `zotwise db build` or `zotwise all`.\n")
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            rows = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in COLUMNS}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        # A corrupt or foreign file is reported in one line, not a traceback; `db build` replaces it.
        alert(f"Corpus database {path} unreadable ({exc}): run `zotwise db build` or `zotwise all`.", out)
        return 1
    try:
        matches: Optional[bool] = meta.get("corpus_fingerprint") == current_fingerprint(cfg)
    except RenderError:
        matches = None   # no snapshot to compare against
    lines: List[str] = [
        f"Corpus database {path}",
        f"Schema version {meta.get('schema_version')}"
        + ("" if meta.get("schema_version") == SCHEMA_VERSION else f" (code expects {SCHEMA_VERSION}: rebuild)"),
        f"Built {meta.get('built_at')}",
        "Matches the current corpus fingerprint: " + _match_words(matches, skipped_records(path)),
        f"Embedding model: {meta.get('embedding_model') or 'none configured'}",
        # The table sizes are detail: one line of the main ones by default, every table with --verbose.
        *(["Rows per table:", *(f"  {t:<15} {n}" for t, n in rows.items())] if verbose_now() else
          [f"Rows: {', '.join(f'{t} {rows[t]}' for t in list(rows)[:4])}; {len(rows)} tables (--verbose lists them)"]),
    ]
    out.write("\n".join(lines) + "\n")
    return 0


def db_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    sub = subcommand("zotwise db", "the corpus database: build it, or see its state", ("build", "status"), argv,
                     ["zotwise db build", "zotwise db status"])
    no_options(f"zotwise db {sub}", "build the corpus database (takes the library lock)" if sub == "build"
               else "the corpus database's schema, build time and row counts, read only", argv[1:])
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    return run_build(cfg, out) if sub == "build" else run_status(cfg, out)

