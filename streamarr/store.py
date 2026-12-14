"""Streamarr job store — tiny sqlite3 record of play jobs.

One row per play request: what was asked for, which stream was picked,
and where it ended up. The picker UI polls the API, which reads this.

Stdlib only.
"""

import sqlite3
import time

from . import config

DEFAULT_DB_PATH = config.get("db_path")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    imdb_id TEXT,
    season INTEGER,
    episode INTEGER,
    tvdb_id INTEGER,
    tmdb_id INTEGER,
    info_hash TEXT,
    status TEXT NOT NULL,
    strm_path TEXT,
    jellyfin_item_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
)
"""


def _connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    conn.commit()
    return conn


def create_job(db_path, kind, title, imdb_id=None, season=None,
               episode=None, tvdb_id=None, tmdb_id=None):
    """Insert a new job with status 'started' and return its id."""
    now = int(time.time())
    with _connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (kind, title, imdb_id, season, episode,"
            " tvdb_id, tmdb_id, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'started', ?, ?)",
            (kind, title, imdb_id, season, episode, tvdb_id, tmdb_id,
             now, now),
        )
        return cur.lastrowid


def update_job(db_path, job_id, **fields):
    """Update allowed columns on a job. Returns True if a row changed."""
    allowed = {"info_hash", "status", "strm_path", "jellyfin_item_id"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return False
    sets["updated_at"] = int(time.time())
    clause = ", ".join(f"{k} = ?" for k in sets)
    with _connect(db_path) as conn:
        cur = conn.execute(
            f"UPDATE jobs SET {clause} WHERE id = ?",
            (*sets.values(), job_id),
        )
        return cur.rowcount > 0


def get_job(db_path, job_id):
    """One job as a dict, or None."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_jobs(db_path, limit=20):
    """Most recent jobs, newest first."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(row) for row in rows]


def find_jobs(db_path, title=None, season=None, episode=None,
              tvdb_id=None, tmdb_id=None):
    """Jobs matching the given episode/movie, newest first.

    Only the filters given are applied — pass season/episode with a
    title (or tvdb_id) to find the stream jobs for one episode.
    """
    clauses = []
    values = []
    for column, value in (("title", title), ("season", season),
                          ("episode", episode), ("tvdb_id", tvdb_id),
                          ("tmdb_id", tmdb_id)):
        if value is not None:
            clauses.append(f"{column} = ?")
            values.append(value)
    query = "SELECT * FROM jobs"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id DESC"
    with _connect(db_path) as conn:
        rows = conn.execute(query, values).fetchall()
    return [dict(row) for row in rows]
