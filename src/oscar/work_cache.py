"""Bounded persistent cache of successful MusicBrainz work responses."""
import json
import sqlite3
import time
from oscar.settings import config_path

TTL = 24 * 60 * 60
MAX_ROWS = 10000

def _connect():
    path = config_path().with_name("musicbrainz-works.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=3)
    db.execute("CREATE TABLE IF NOT EXISTS works (id TEXT PRIMARY KEY, fetched REAL NOT NULL, payload TEXT NOT NULL)")
    return db

def valid(identity, payload):
    return isinstance(payload, dict) and payload.get("id") == identity and isinstance(payload.get("relations"), list)

def get(identity, *, now=None):
    now = time.time() if now is None else now
    try:
        with _connect() as db:
            row = db.execute("SELECT fetched,payload FROM works WHERE id=?", (identity,)).fetchone()
        if row and 0 <= now - row[0] < TTL:
            payload = json.loads(row[1])
            if valid(identity, payload):
                return payload
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None

def put(identity, payload, *, now=None):
    if not valid(identity, payload):
        return
    now = time.time() if now is None else now
    try:
        raw = json.dumps(payload, ensure_ascii=False)
        if len(raw.encode("utf-8")) > 1_000_000:
            return
        with _connect() as db:
            db.execute("DELETE FROM works WHERE fetched <= ?", (now - TTL,))
            db.execute("INSERT OR REPLACE INTO works VALUES (?,?,?)", (identity, now, raw))
            db.execute("DELETE FROM works WHERE id IN (SELECT id FROM works ORDER BY fetched DESC LIMIT -1 OFFSET ?)", (MAX_ROWS,))
    except (OSError, sqlite3.Error, ValueError):
        pass
