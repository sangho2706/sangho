import json
import sqlite3
import threading
import time
from pathlib import Path

from .config import DEFAULT_SETTINGS

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, name TEXT, path TEXT UNIQUE,
  memory TEXT DEFAULT '', test_command TEXT DEFAULT '', created REAL);
CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY, project_id INTEGER, title TEXT, created REAL);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, conv_id INTEGER, role TEXT, content TEXT,
  status TEXT DEFAULT 'done', created REAL);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, project_id INTEGER, conv_id INTEGER, title TEXT,
  spec TEXT, status TEXT, model TEXT, effort TEXT, require_plan INTEGER DEFAULT 1,
  branch TEXT, worktree TEXT, base_branch TEXT, base_commit TEXT,
  plan TEXT DEFAULT '', summary TEXT DEFAULT '', test_result TEXT DEFAULT '', error TEXT DEFAULT '',
  cost REAL DEFAULT 0, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS task_events(id INTEGER PRIMARY KEY, task_id INTEGER, ts REAL, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS peers(id INTEGER PRIMARY KEY, name TEXT, url TEXT UNIQUE, token TEXT, created REAL);
CREATE TABLE IF NOT EXISTS peer_convs(conv_id INTEGER, peer_id INTEGER, remote_conv INTEGER, seen INTEGER DEFAULT 0,
  PRIMARY KEY(conv_id, peer_id));
CREATE INDEX IF NOT EXISTS ix_msg ON messages(conv_id);
CREATE INDEX IF NOT EXISTS ix_ev ON task_events(task_id);
"""


class DB:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            for col in ("guess_reason TEXT DEFAULT ''", "locked INTEGER DEFAULT 0"):
                try:
                    self.conn.execute(f"ALTER TABLE conversations ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass  # 이미 있음
            for col in ("auto_merge INTEGER DEFAULT 0", "resumed INTEGER DEFAULT 0"):
                try:
                    self.conn.execute(f"ALTER TABLE tasks ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            self.conn.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    def update(self, table: str, id_: int, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE {table} SET {cols} WHERE id=?", (*fields.values(), id_))

    # settings
    def settings(self) -> dict:
        s = dict(DEFAULT_SETTINGS)
        for r in self.q("SELECT key,value FROM settings"):
            s[r["key"]] = json.loads(r["value"])
        return s

    def set_settings(self, patch: dict):
        for k, v in patch.items():
            if k in DEFAULT_SETTINGS:
                self.x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (k, json.dumps(v)))

    @staticmethod
    def now() -> float:
        return time.time()
