"""Encrypted storage (SQLite + Fernet): API credentials, OAuth tokens, users and audit log."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Optional

from cryptography.fernet import Fernet


class Store:
    def __init__(self, path: str, key: str):
        self._fernet = Fernet(key.encode() if isinstance(key, str) else key)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(
            """
            PRAGMA busy_timeout=5000;
            CREATE TABLE IF NOT EXISTS tokens (
                user_oid TEXT NOT NULL, service TEXT NOT NULL,
                blob BLOB NOT NULL, updated REAL NOT NULL,
                PRIMARY KEY (user_oid, service));
            CREATE TABLE IF NOT EXISTS creds (
                user_oid TEXT NOT NULL, service TEXT NOT NULL,
                blob BLOB NOT NULL, updated REAL NOT NULL, updated_by TEXT NOT NULL,
                PRIMARY KEY (user_oid, service));
            CREATE TABLE IF NOT EXISTS users (
                oid TEXT PRIMARY KEY, upn TEXT, name TEXT, last_seen REAL);
            CREATE TABLE IF NOT EXISTS audit (
                ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
                target TEXT, service TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS clients (
                service TEXT PRIMARY KEY, blob BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS pending (
                state TEXT PRIMARY KEY, blob BLOB NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS reports (
                id TEXT PRIMARY KEY, owner_oid TEXT NOT NULL,
                blob BLOB NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
            """
        )

    def _enc(self, data: dict) -> bytes:
        return self._fernet.encrypt(json.dumps(data).encode())

    def _dec(self, blob: bytes) -> dict:
        return json.loads(self._fernet.decrypt(blob))

    def _q(self, sql: str, args: tuple = ()) -> list:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> None:
        with self._lock, self._db:
            self._db.execute(sql, args)

    # --- API credentials per user per service (admin portal) ---
    def get_cred(self, oid: str, service: str) -> Optional[dict]:
        rows = self._q("SELECT blob FROM creds WHERE user_oid=? AND service=?", (oid, service))
        return self._dec(rows[0][0]) if rows else None

    def put_cred(self, oid: str, service: str, values: dict, actor: str) -> None:
        self._x("INSERT OR REPLACE INTO creds VALUES (?,?,?,?,?)",
                (oid, service, self._enc(values), time.time(), actor))

    def delete_cred(self, oid: str, service: str) -> None:
        self._x("DELETE FROM creds WHERE user_oid=? AND service=?", (oid, service))

    def cred_status(self) -> dict[tuple[str, str], tuple[float, str]]:
        return {(o, s): (u, by) for o, s, u, by in
                self._q("SELECT user_oid, service, updated, updated_by FROM creds")}

    # --- users ---
    def upsert_user(self, oid: str, upn: str, name: str, seen: bool = False) -> None:
        with self._lock, self._db:
            self._db.execute(
                """INSERT INTO users (oid, upn, name, last_seen) VALUES (?,?,?,?)
                   ON CONFLICT(oid) DO UPDATE SET upn=excluded.upn, name=excluded.name,
                   last_seen=COALESCE(excluded.last_seen, users.last_seen)""",
                (oid, upn, name, time.time() if seen else None),
            )

    def get_user(self, oid: str) -> Optional[dict]:
        rows = self._q("SELECT oid, upn, name, last_seen FROM users WHERE oid=?", (oid,))
        return dict(zip(("oid", "upn", "name", "last_seen"), rows[0], strict=True)) if rows else None

    def list_users(self) -> list[dict]:
        rows = self._q("SELECT oid, upn, name, last_seen FROM users ORDER BY lower(name)")
        return [dict(zip(("oid", "upn", "name", "last_seen"), r, strict=True)) for r in rows]

    def delete_user(self, oid: str) -> None:
        with self._lock, self._db:
            for t, col in (("creds", "user_oid"), ("tokens", "user_oid"), ("reports", "owner_oid"), ("users", "oid")):
                self._db.execute(f"DELETE FROM {t} WHERE {col}=?", (oid,))

    # --- audit ---
    def audit(self, actor: str, action: str, target: str = "", service: str = "", detail: str = "") -> None:
        self._x("INSERT INTO audit VALUES (?,?,?,?,?,?)", (time.time(), actor, action, target, service, detail))

    def list_audit(self, limit: int = 200) -> list[dict]:
        rows = self._q("SELECT ts, actor, action, target, service, detail FROM audit ORDER BY ts DESC LIMIT ?", (limit,))
        return [dict(zip(("ts", "actor", "action", "target", "service", "detail"), r, strict=True)) for r in rows]

    # --- OAuth tokens per user (services with auth.type oauth) ---
    def get_token(self, oid: str, service: str) -> Optional[dict]:
        rows = self._q("SELECT blob FROM tokens WHERE user_oid=? AND service=?", (oid, service))
        return self._dec(rows[0][0]) if rows else None

    def put_token(self, oid: str, service: str, token: dict) -> None:
        self._x("INSERT OR REPLACE INTO tokens VALUES (?,?,?,?)", (oid, service, self._enc(token), time.time()))

    def delete_token(self, oid: str, service: str) -> None:
        self._x("DELETE FROM tokens WHERE user_oid=? AND service=?", (oid, service))

    def token_status(self) -> dict[tuple[str, str], float]:
        return {(o, s): u for o, s, u in self._q("SELECT user_oid, service, updated FROM tokens")}

    def get_client(self, service: str) -> Optional[dict]:
        rows = self._q("SELECT blob FROM clients WHERE service=?", (service,))
        return self._dec(rows[0][0]) if rows else None

    def put_client(self, service: str, data: dict) -> None:
        self._x("INSERT OR REPLACE INTO clients VALUES (?,?)", (service, self._enc(data)))

    def put_pending(self, state: str, data: dict, ttl: int = 900) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM pending WHERE expires < ?", (time.time(),))
            self._db.execute("INSERT INTO pending VALUES (?,?,?)", (state, self._enc(data), time.time() + ttl))

    # --- report pages (content encrypted, deleted after expiry) ---
    def put_report(self, report_id: str, owner_oid: str, data: dict, ttl_seconds: int) -> float:
        now = time.time()
        with self._lock, self._db:
            self._db.execute("DELETE FROM reports WHERE expires < ?", (now,))
            self._db.execute("INSERT INTO reports VALUES (?,?,?,?,?)",
                             (report_id, owner_oid, self._enc(data), now, now + ttl_seconds))
        return now + ttl_seconds

    def get_report(self, report_id: str) -> Optional[dict]:
        """{"owner_oid", "created", "expires", **data} or None when unknown or expired."""
        rows = self._q("SELECT owner_oid, blob, created, expires FROM reports WHERE id=?", (report_id,))
        if not rows or rows[0][3] < time.time():
            return None
        owner, blob, created, expires = rows[0]
        return {"owner_oid": owner, "created": created, "expires": expires, **self._dec(blob)}

    def delete_expired_reports(self) -> None:
        self._x("DELETE FROM reports WHERE expires < ?", (time.time(),))

    def pop_pending(self, state: str) -> Optional[dict[str, Any]]:
        with self._lock, self._db:
            row = self._db.execute("SELECT blob, expires FROM pending WHERE state=?", (state,)).fetchone()
            self._db.execute("DELETE FROM pending WHERE state=?", (state,))
        if not row or row[1] < time.time():
            return None
        return self._dec(row[0])
