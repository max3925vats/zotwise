"""What the stores that model runs write (concept summaries, equation fills) share: how long a reader waits for a
writer, and the route column on a stored row."""

import sqlite3

# Seconds a read-only reader waits for a writer's lock. Triage and the render read these stores while a run may be
# writing them; SQLite's default of 5 s gave up on an ordinary write.
READ_TIMEOUT = 60.0


def mark_route(conn: sqlite3.Connection, table: str, route: str) -> None:
    """The route of the row just inserted, in a `route` column added the first time one is written."""
    if "route" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN route TEXT")
    conn.execute(f"UPDATE {table} SET route = ? WHERE rowid = last_insert_rowid()", (route,))


__all__ = ["READ_TIMEOUT", "mark_route"]
