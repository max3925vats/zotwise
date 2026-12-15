"""`schema()` and `sql(query)`.

`sql` runs one read-only statement. Three layers, each enough alone for writes: the file is opened
`mode=ro`, the connection is `query_only`, and an authorizer allows only reading. The text check
(one statement, starting SELECT or WITH) comes first so a refusal names the problem plainly; the
authorizer is what refuses `WITH ... DELETE`, PRAGMA and ATTACH whatever the text looks like.
"""

import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..config import Config
from .common import Refusal, cites, connect_ro

SQL_MAX_ROWS = 200
SQL_TIMEOUT_S = 5.0
# Beside this module, so an installed package carries it and the repo's docs/ folder stays the website alone.
GUIDE_PATH = Path(__file__).resolve().parent / "schema_guide.md"

# Authorizer actions a read needs: the statement itself, reading columns, calling functions, a recursive CTE.
_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
# Quoted literals and identifiers, or comments, matched left to right in one pass: whichever starts first wins, so
# `--` or `/*` inside 'a--b' stays text and a quote inside a comment opens nothing. An unclosed `/*` runs to the
# end, as SQLite reads it.
_LITERAL = r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\[[^\]]*\]"
_LITERAL_OR_COMMENT = re.compile(_LITERAL + r"|--[^\n]*|/\*.*?(?:\*/|\Z)", re.DOTALL)
_FIRST_WORD = re.compile(r"^\s*([A-Za-z]+)")
# Enum-like columns whose live values schema() lists (study_type, kinds, relations).
ENUM_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("papers", "study_type"), ("papers", "study_type_secondary"), ("papers", "scale"),
    ("papers", "overall_confidence"), ("paper_concepts", "category"), ("paper_concepts", "used_as"),
    ("exhibits", "kind"), ("issues", "kind"), ("list_items", "field"), ("key_citations", "relation"),
    ("concept_links", "type"), ("fts", "field"), ("concept_summaries", "explainer_kind"), ("concept_fts", "part"),
)

# A column with more distinct values than this is free text, not an enum, and its values are not listed.
ENUM_MAX_VALUES = 50


def _authorize(action: int, arg1: Any, arg2: Any, *_: Any) -> int:
    if action in _ALLOWED:
        return sqlite3.SQLITE_OK
    # FTS5 reads `PRAGMA data_version` itself on every MATCH; reading it (no value given) changes nothing.
    if action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version" and arg2 is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def check_statement(query: str) -> str:
    """The statement, stripped, when it is one SELECT or WITH; otherwise a Refusal saying why."""
    text = (query or "").strip()
    if not text:
        raise Refusal("empty query")
    body = _strip_comments(text).strip().rstrip(";").strip()
    if not sqlite3.complete_statement(body + ";") or ";" in _strip_strings(body):
        raise Refusal("only one statement per call")
    word = _FIRST_WORD.match(body)
    if word is None or word.group(1).upper() not in ("SELECT", "WITH"):
        raise Refusal("only a single SELECT or WITH statement is accepted (read-only)")
    return body


def _strip_comments(sql: str) -> str:
    """The statement with its comments blanked and every quoted literal kept byte for byte."""
    return _LITERAL_OR_COMMENT.sub(lambda m: " " if m.group(0)[:2] in ("--", "/*") else m.group(0), sql)


def _strip_strings(sql: str) -> str:
    """The text outside quoted literals and identifiers, so a ';' inside 'a;b' is not two statements."""
    return re.sub(_LITERAL, "''", sql)


def run_sql(cfg: Config, query: str, max_rows: int = SQL_MAX_ROWS, timeout_s: float = SQL_TIMEOUT_S) -> Dict[str, Any]:
    """Columns, up to `max_rows` rows, and whether the result or the clock cut it."""
    body = check_statement(query)
    conn = connect_ro(cfg.corpus_db_path)
    try:
        conn.set_authorizer(_authorize)
        deadline = time.monotonic() + timeout_s
        # Called every 1,000 virtual machine steps; a non-zero return interrupts the statement.
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        try:
            cur = conn.execute(body)
            rows = cur.fetchmany(max_rows + 1)
        except (sqlite3.DatabaseError, sqlite3.Warning) as exc:
            # sqlite3.ProgrammingError ("one statement at a time") lands here too.
            text = str(exc)
            if "interrupted" in text:
                raise Refusal(f"stopped after {timeout_s:.0f} seconds: narrow the query") from None
            if "not authorized" in text or "authorization denied" in text:
                raise Refusal("refused: the statement does more than read (read-only database)") from None
            raise Refusal(f"SQL error: {text}") from None
        columns = [d[0] for d in cur.description or []]
        cut = len(rows) > max_rows
        rows = [list(r) for r in rows[:max_rows]]
        if "item_key" in columns:
            # Rows naming a paper carry its cite string, built here, never by the model.
            # The lookup runs after the clock was set, so it is cleared first.
            conn.set_progress_handler(None, 0)
            at = columns.index("item_key")
            found = cites(conn, cfg.vault_root, [r[at] for r in rows])
            columns = [*columns, "cite"]
            rows = [[*r, found.get(r[at])] for r in rows]
    finally:
        conn.close()
    return {"columns": columns, "rows": rows, "row_count": len(rows),
            "truncated": cut, "note": f"cut at {max_rows} rows: add a LIMIT or narrow the query" if cut else None}


def _enum_values(conn: sqlite3.Connection, tables: set) -> List[str]:
    lines = []
    for table, column in ENUM_COLUMNS:
        if table not in tables:
            continue
        values = [r[0] for r in conn.execute(
            f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL ORDER BY 1 LIMIT ?',
            (ENUM_MAX_VALUES + 1,))]
        if len(values) > ENUM_MAX_VALUES:
            # A free-text column (paper_concepts.used_as has thousands of phrases): listing them made schema()
            # over a million characters, so it is named as free text instead.
            count = conn.execute(f'SELECT count(DISTINCT "{column}") FROM "{table}"').fetchone()[0]
            lines.append(f"- {table}.{column}: free text, {count} distinct values (not listed; query them with sql)")
            continue
        lines.append(f"- {table}.{column}: {', '.join(map(str, values)) or '(none yet)'}")
    return lines


def schema_text(cfg: Config, guide_path: Path = GUIDE_PATH) -> str:
    """The hand-written guide followed by the live schema (CREATE statements, meta, enum values)."""
    conn = connect_ro(cfg.corpus_db_path)
    try:
        objects = conn.execute(
            "SELECT name, type, sql FROM sqlite_master WHERE sql IS NOT NULL AND type IN ('table', 'index') "
            "ORDER BY type DESC, name").fetchall()
        # FTS5 keeps shadow tables (fts_data, fts_idx, ...) beside the virtual table; they are not for queries.
        virtual = {o["name"] for o in objects if o["sql"].upper().startswith("CREATE VIRTUAL TABLE")}
        shown = [o for o in objects if not any(o["name"].startswith(v + "_") for v in virtual)]
        tables = {o["name"] for o in shown if o["type"] == "table"}
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")} if "meta" in tables else {}
        enums = _enum_values(conn, tables)
    finally:
        conn.close()
    head = [f"# corpus.sqlite (schema {meta.get('schema_version', '?')}, built {meta.get('built_at', '?')})", "",
            "## Rows per table", ""]
    head += [f"- {k[5:]}: {v}" for k, v in sorted(meta.items()) if k.startswith("rows.")]
    head += ["", "## Tables (live)", "", "```sql"]
    head += [o["sql"].strip() + ";" for o in shown if o["type"] == "table"]
    head += ["```", "", "## Enum values (live)", "", *enums, ""]
    try:
        guide = guide_path.read_text(encoding="utf-8")
    except OSError:
        guide = "(guide schema_guide.md missing)"
    # The guide first: when the schema comes in parts, part 1 is the part that matters most.
    return guide.rstrip("\n") + "\n\n" + "\n".join(head) + "\n"
