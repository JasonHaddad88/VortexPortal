"""Schema + queries for the Vortex hub.

Two interchangeable storage backends, chosen at init() time:

  * **SQLite** (default, zero-config): a local file, per-call connections.
    Byte-for-byte the pre-V6 behaviour. If VORTEX_SYNC_URL is unset this
    is what you get and nothing about the deployment changes.

  * **libSQL embedded replica** (opt-in via VORTEX_SYNC_URL +
    VORTEX_SYNC_TOKEN): a local replica file kept in sync with a remote
    primary (Turso or any libSQL server). Reads are served from the
    local file -- instant and offline-capable. Writes go to the remote
    primary; db.sync() pulls the canonical state back into the replica.

    The honest CAP trade-off (explained to and accepted by the operator):
    while the remote is unreachable the hub is effectively READ-ONLY.
    Existing logins survive (session lookup is a local read) and you can
    browse, but you can't pair new devices / create users until the
    remote is back. touch_device() is deliberately best-effort so a
    transient outage never breaks live agent connections.

Token storage rule: we store SHA-256 hashes of agent tokens (and never
the plaintext), so a leaked DB doesn't grant agent access. Agent tokens
are 32 bytes of os.urandom, so SHA-256 is safe without a KDF. Session
tokens are likewise stored as hashes.
"""

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any, Iterator, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    UNIQUE NOT NULL,
    password_hash TEXT    NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
    code        TEXT PRIMARY KEY,
    created_by  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    used_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    used_at     INTEGER
);

CREATE TABLE IF NOT EXISTS devices (
    id              TEXT    PRIMARY KEY,
    owner_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name            TEXT    NOT NULL,
    token_hash      TEXT    NOT NULL,
    paired_at       INTEGER NOT NULL,
    last_seen       INTEGER,
    characteristics TEXT
);
CREATE INDEX IF NOT EXISTS idx_devices_owner ON devices(owner_id);

CREATE TABLE IF NOT EXISTS pairing_codes (
    code        TEXT    PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_name TEXT,
    expires_at  INTEGER NOT NULL,
    used        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS device_locks (
    device_id   TEXT    PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    holder      TEXT    NOT NULL,
    label       TEXT,
    acquired_at INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS theft_state (
    device_id  TEXT    PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    armed      INTEGER NOT NULL DEFAULT 0,
    armed_at   INTEGER,
    armed_by   INTEGER,
    interval_s INTEGER NOT NULL DEFAULT 300,
    opts       TEXT,
    last_run   INTEGER
);

CREATE TABLE IF NOT EXISTS theft_media (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id  TEXT    NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    owner_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT    NOT NULL,
    created_at INTEGER NOT NULL,
    path       TEXT,
    mime       TEXT,
    size       INTEGER,
    meta       TEXT,
    trigger    TEXT
);
CREATE INDEX IF NOT EXISTS idx_theft_media_dev
    ON theft_media(device_id, created_at);

CREATE TABLE IF NOT EXISTS account_tokens (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT    NOT NULL UNIQUE,
    label      TEXT,
    created_at INTEGER NOT NULL,
    last_used  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_account_tokens_user
    ON account_tokens(user_id);

CREATE TABLE IF NOT EXISTS node_endpoints (
    url       TEXT    PRIMARY KEY,
    label     TEXT,
    last_seen INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS device_presence (
    device_id TEXT    PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    node_url  TEXT    NOT NULL,
    last_seen INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    owner_id   INTEGER,            -- account the target device belongs to
    actor_id   INTEGER,            -- users.id who acted (null = device/system)
    actor_name TEXT,               -- username snapshot (survives user deletion)
    device_id  TEXT,               -- target device id (no FK: keep rows post-delete)
    action     TEXT    NOT NULL,   -- e.g. input / file_write / theft_arm / camera_capture
    detail     TEXT,               -- short human detail (input type, path, ...)
    node_url   TEXT,               -- which hub node served the action
    ok         INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_audit_owner_ts ON audit_log(owner_id, ts);

CREATE TABLE IF NOT EXISTS device_peers (
    device_id  TEXT PRIMARY KEY,
    hosts      TEXT NOT NULL,
    port       INTEGER,
    ticket     TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS device_commands (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id    TEXT NOT NULL,
    op           TEXT NOT NULL,
    args_json    TEXT NOT NULL DEFAULT '{}',
    created_by   TEXT,
    created_at   INTEGER NOT NULL,
    executed_at  INTEGER,
    result_json  TEXT,
    error        TEXT
);
"""


_db_path: Optional[Path] = None
_backend: "Optional[_Backend]" = None
_init_lock = Lock()


def _split_sql(script: str) -> list:
    """Split a multi-statement script on ';'. Safe for our schema, which
    contains no semicolons inside statements (no triggers / string
    literals with ';'). Used for the libSQL path, which has no
    executescript()."""
    return [s.strip() for s in script.split(";") if s.strip()]


# ---------------------------------------------------------------------------
# libSQL adapters -- present the small sqlite3-ish surface the ~25 query
# functions rely on (con.execute(...).fetchone()/fetchall(), .lastrowid,
# .rowcount, con.executescript(), con.commit()) and normalise rows to
# plain dicts so `row["col"]` and `dict(row)` work exactly like
# sqlite3.Row downstream.
# ---------------------------------------------------------------------------
class _LibsqlCur:
    def __init__(self, cur):
        self._cur = cur

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def rowcount(self):
        return self._cur.rowcount

    def _cols(self):
        desc = self._cur.description
        return [d[0] for d in desc] if desc else []

    def fetchone(self):
        row = self._cur.fetchone()
        if row is None:
            return None
        cols = self._cols()
        return {cols[i]: row[i] for i in range(len(cols))}

    def fetchall(self):
        rows = self._cur.fetchall()
        cols = self._cols()
        return [{cols[i]: r[i] for i in range(len(cols))} for r in rows]


class _LibsqlConn:
    def __init__(self, conn):
        self._c = conn

    def execute(self, sql: str, params: tuple = ()):
        return _LibsqlCur(self._c.execute(sql, params))

    def executescript(self, script: str):
        for stmt in _split_sql(script):
            self._c.execute(stmt)

    def commit(self):
        try:
            self._c.commit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Turso / libSQL **remote HTTP** backend (V5.11) — pure Python, httpx only.
# This is the path that works on Termux/Android, where the embedded
# replica's Rust extension (libsql-experimental) has no usable wheel.
# Speaks Hrana-over-HTTP (`POST {base}/v2/pipeline`). Remote-only: every
# query is a network round-trip, no local replica / offline reads — the
# CAP trade-off the operator accepted by choosing this transport.
# ---------------------------------------------------------------------------
def _turso_http_url(sync_url: str) -> str:
    """libsql://host  ->  https://host  (Hrana-over-HTTP base)."""
    u = (sync_url or "").strip()
    if u.startswith("libsql://"):
        u = "https://" + u[len("libsql://"):]
    elif u.startswith("wss://"):
        u = "https://" + u[len("wss://"):]
    elif u.startswith("ws://"):
        u = "http://" + u[len("ws://"):]
    return u.rstrip("/")


def _hrana_arg(v: Any) -> dict:
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray)):
        return {"type": "blob",
                "base64": base64.b64encode(bytes(v)).decode("ascii")}
    return {"type": "text", "value": str(v)}


def _hrana_val(c: Any) -> Any:
    if not isinstance(c, dict):
        return c
    t = c.get("type")
    if t in (None, "null"):
        return None
    if t == "integer":
        try:
            return int(c.get("value"))
        except (TypeError, ValueError):
            return c.get("value")
    if t == "float":
        try:
            return float(c.get("value"))
        except (TypeError, ValueError):
            return c.get("value")
    if t == "blob":
        try:
            return base64.b64decode(c.get("base64", ""))
        except Exception:
            return b""
    return c.get("value")


class _TursoHttpCur:
    """Mirrors _LibsqlCur: dict rows, .lastrowid, .rowcount."""

    def __init__(self, result: Optional[dict]):
        r = result or {}
        self._cols = [c.get("name") for c in (r.get("cols") or [])]
        self._rows = [
            {self._cols[i]: _hrana_val(cell) for i, cell in enumerate(row)}
            for row in (r.get("rows") or [])
        ]
        lir = r.get("last_insert_rowid")
        try:
            self.lastrowid = int(lir) if lir is not None else None
        except (TypeError, ValueError):
            self.lastrowid = None
        self.rowcount = int(r.get("affected_row_count") or 0)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _TursoHttpConn:
    def __init__(self, backend: "_TursoHttpBackend"):
        self._b = backend

    def execute(self, sql: str, params: tuple = ()):
        res = self._b._pipeline([(sql, tuple(params))])
        return _TursoHttpCur(res[0])

    def executescript(self, script: str):
        stmts = [(s, ()) for s in _split_sql(script)]
        if stmts:
            self._b._pipeline(stmts)

    def commit(self):
        pass  # each _pipeline() auto-commits server-side


class _Backend:
    @contextmanager
    def connect(self) -> Iterator[Any]:
        raise NotImplementedError

    def sync(self) -> bool:
        return False

    def close(self) -> None:
        pass


class _SqliteBackend(_Backend):
    """Per-call connections, sqlite3.Row rows. Identical to pre-V6."""

    def __init__(self, path: Path):
        self._path = path

    @contextmanager
    def connect(self) -> Iterator[Any]:
        con = sqlite3.connect(self._path, isolation_level=None, timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA journal_mode = WAL")
        try:
            yield con
        finally:
            con.close()


class _LibsqlBackend(_Backend):
    """One long-lived embedded-replica connection guarded by a lock.

    libSQL connections are not safe under concurrent use, and FastAPI
    runs sync route handlers in a threadpool, so every access serialises
    through _lock. Cheap given how rare hub writes are.
    """

    def __init__(self, path: Path, sync_url: str, auth_token: str):
        import libsql_experimental as libsql  # noqa: F401  (import-guarded by caller)
        self._conn = libsql.connect(
            str(path), sync_url=sync_url, auth_token=auth_token,
        )
        # Initial pull so reads see the canonical state immediately.
        self._conn.sync()
        self._lock = Lock()

    @contextmanager
    def connect(self) -> Iterator[Any]:
        with self._lock:
            yield _LibsqlConn(self._conn)

    def sync(self) -> bool:
        with self._lock:
            self._conn.sync()
        return True

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


class _TursoHttpBackend(_Backend):
    """Remote-only Turso over Hrana-HTTP. Pure Python (httpx). One
    lock-guarded httpx.Client; every _connect() call round-trips. No
    local file, so sync() is a no-op (reads are always canonical)."""

    def __init__(self, base_url: str, auth_token: str):
        import httpx  # hub dependency; lazy so SQLite-only needs nothing
        self._endpoint = _turso_http_url(base_url) + "/v2/pipeline"
        self._headers = {"Content-Type": "application/json"}
        if auth_token:
            self._headers["Authorization"] = f"Bearer {auth_token}"
        self._lock = Lock()
        # Snappy timeout: a slow mobile link shouldn't make the caller
        # wait ~20 s per round-trip (init does several). Fail fast and
        # let init() fall back / the UI report it.
        self._client = httpx.Client(
            timeout=httpx.Timeout(8.0, connect=6.0))
        # Probe immediately so init() can fall back cleanly on failure.
        self._pipeline([("SELECT 1", ())])

    def _pipeline(self, stmts):
        body = {"requests": [
            {"type": "execute",
             "stmt": {"sql": sql,
                      "args": [_hrana_arg(p) for p in params],
                      "want_rows": True}}
            for sql, params in stmts
        ] + [{"type": "close"}]}
        with self._lock:
            r = self._client.post(self._endpoint, headers=self._headers,
                                  content=json.dumps(body))
        if r.status_code != 200:
            raise RuntimeError(
                f"Turso HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        out = []
        for item in data.get("results", []):
            if item.get("type") == "error":
                err = item.get("error") or {}
                raise RuntimeError(
                    f"Turso error: {err.get('message') or err}")
            resp = item.get("response") or {}
            if resp.get("type") == "execute":
                out.append(resp.get("result") or {})
        return out

    @contextmanager
    def connect(self) -> Iterator[Any]:
        yield _TursoHttpConn(self)

    def sync(self) -> bool:
        return False  # remote-only: every read is already canonical

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


def http_probe(sync_url: str, auth_token: str) -> None:
    """Validate a Turso URL+token over plain HTTP (no Rust). Raises on
    failure. Used by the Settings/Setup 'Test connection' so it works on
    Termux too."""
    _TursoHttpBackend(sync_url, auth_token).close()


def init(db_path: Path, sync_url: Optional[str] = None,
         sync_token: Optional[str] = None) -> None:
    """Select the backend and create the schema if missing. Re-callable
    (used by the V5.7 pre-auth /setup live re-init).

    Backend: libSQL embedded replica if a sync URL is given AND the
    libsql_experimental package imports AND the initial connect+sync
    succeeds; otherwise plain local SQLite. Falling back rather than
    refusing to start is deliberate -- a dead remote at boot shouldn't
    take the whole hub down when a perfectly good local file exists.

    sync_url/sync_token are passed EXPLICITLY by the caller (resolved
    through the config precedence chain). They default to the env vars
    only when not supplied, so the caller never has to poison
    os.environ to re-resolve a changed config.json.
    """
    global _db_path, _backend
    with _init_lock:
        _db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)

        if sync_url is None:
            sync_url = os.environ.get("VORTEX_SYNC_URL", "")
        if sync_token is None:
            sync_token = os.environ.get("VORTEX_SYNC_TOKEN", "")
        sync_url = (sync_url or "").strip()
        sync_token = (sync_token or "").strip()

        if sync_url:
            try:
                _backend = _LibsqlBackend(db_path, sync_url, sync_token)
                print(f"==> DB: libSQL embedded replica "
                      f"(local {db_path}, remote {sync_url})")
            except Exception as e:
                # No embedded-replica wheel here (typically Termux/Android).
                # Try the pure-Python remote HTTP backend before giving up
                # on the remote entirely.
                print(
                    f"!! libSQL embedded replica unavailable ({e!r}); "
                    f"trying pure-Python Turso HTTP backend…",
                    file=sys.stderr,
                )
                try:
                    _backend = _TursoHttpBackend(sync_url, sync_token)
                    print(f"==> DB: Turso remote HTTP "
                          f"({_turso_http_url(sync_url)}) — remote-only, "
                          f"no local replica / offline reads on this host.")
                except Exception as e2:
                    print(
                        f"!! Turso HTTP backend also unavailable ({e2!r}); "
                        f"falling back to local-only SQLite at {db_path}. "
                        f"Login / pairing work locally but won't replicate "
                        f"until the remote is reachable and the hub "
                        f"restarts.",
                        file=sys.stderr,
                    )
                    _backend = _SqliteBackend(db_path)
        else:
            _backend = _SqliteBackend(db_path)

        with _connect() as con:
            con.executescript(_SCHEMA)
            _migrate(con)
            con.commit()


def is_remote() -> bool:
    """True when the ACTIVE backend is the shared remote database. False on
    plain SQLite -- including the empty local file init() falls back to when
    a configured remote can't be reached."""
    return _backend is not None and not isinstance(_backend, _SqliteBackend)


def _migrate(con) -> None:
    """Idempotent column additions. _SCHEMA only CREATEs IF NOT EXISTS, so
    an already-existing devices table won't pick up new columns — add them
    here, guarded by PRAGMA table_info so re-runs are no-ops. Works on both
    the sqlite3 and libSQL backends (both expose execute().fetchall())."""
    cols = {r["name"] for r in
            con.execute("PRAGMA table_info(devices)").fetchall()}
    if "characteristics" not in cols:
        # V5.5: free-form device characteristics captured at self-register.
        con.execute("ALTER TABLE devices ADD COLUMN characteristics TEXT")


def sync() -> bool:
    """Pull the remote primary's latest state into the local replica.

    No-op (returns False) in plain-SQLite mode. Never raises -- a sync
    failure (remote unreachable) is logged and swallowed so the caller's
    background loop never dies. Returns True iff a real sync ran.
    """
    if _backend is None:
        return False
    try:
        return _backend.sync()
    except Exception as e:
        print(f"!! db.sync() failed (remote unreachable?): {e}",
              file=sys.stderr)
        return False


@contextmanager
def _connect() -> Iterator[Any]:
    if _backend is None:
        raise RuntimeError("db.init() not called")
    with _backend.connect() as con:
        yield con


# ---------------------------------------------------------------------------
# Hash helpers
# ---------------------------------------------------------------------------
def hash_token(token: str) -> str:
    """SHA-256 of an opaque token. Safe because tokens are 32 bytes random."""
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str) -> str:
    """PBKDF2-SHA256, 200k iterations. Pure stdlib."""
    salt = os.urandom(16)
    iters = 200_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iters)
    return f"pbkdf2_sha256${iters}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters_s, salt_h, digest_h = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_h)
        expected = bytes.fromhex(digest_h)
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt, int(iters_s),
        )
        return secrets.compare_digest(candidate, expected)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
def create_user(username: str, password: str, is_admin: bool = False) -> int:
    with _connect() as con:
        cur = con.execute(
            "INSERT INTO users (username, password_hash, is_admin, created_at) "
            "VALUES (?, ?, ?, ?)",
            (username, hash_password(password), 1 if is_admin else 0, int(time.time())),
        )
        return cur.lastrowid


def get_user_by_username(username: str) -> Optional[dict]:
    with _connect() as con:
        row = con.execute(
            "SELECT id, username, password_hash, is_admin, created_at "
            "FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        return dict(row) if row else None


def get_user_by_id(user_id: int) -> Optional[dict]:
    with _connect() as con:
        row = con.execute(
            "SELECT id, username, is_admin, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def user_count() -> int:
    with _connect() as con:
        row = con.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"])


# ---------------------------------------------------------------------------
# Invites
# ---------------------------------------------------------------------------
def create_invite(created_by: int) -> str:
    code = secrets.token_urlsafe(12)
    with _connect() as con:
        con.execute(
            "INSERT INTO invites (code, created_by, created_at) VALUES (?, ?, ?)",
            (code, created_by, int(time.time())),
        )
    return code


def list_invites(created_by: int) -> list:
    with _connect() as con:
        rows = con.execute(
            "SELECT code, created_at, used_by, used_at FROM invites "
            "WHERE created_by = ? ORDER BY created_at DESC",
            (created_by,),
        ).fetchall()
        return [dict(r) for r in rows]


def consume_invite(code: str, user_id: int) -> bool:
    """Mark an invite as used by the given user. Returns True if it was valid."""
    with _connect() as con:
        cur = con.execute(
            "UPDATE invites SET used_by = ?, used_at = ? "
            "WHERE code = ? AND used_by IS NULL",
            (user_id, int(time.time()), code),
        )
        return cur.rowcount > 0


def invite_is_valid(code: str) -> bool:
    with _connect() as con:
        row = con.execute(
            "SELECT 1 FROM invites WHERE code = ? AND used_by IS NULL",
            (code,),
        ).fetchone()
        return row is not None


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------
def create_device(device_id: str, owner_id: int, name: str, token: str,
                   characteristics: Optional[str] = None) -> None:
    with _connect() as con:
        con.execute(
            "INSERT INTO devices "
            "(id, owner_id, name, token_hash, paired_at, characteristics) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, owner_id, name, hash_token(token),
             int(time.time()), characteristics),
        )


def list_devices(owner_id: int) -> list:
    with _connect() as con:
        rows = con.execute(
            "SELECT id, name, paired_at, last_seen, characteristics "
            "FROM devices WHERE owner_id = ? ORDER BY paired_at DESC",
            (owner_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_device(device_id: str) -> Optional[dict]:
    with _connect() as con:
        row = con.execute(
            "SELECT id, owner_id, name, token_hash, paired_at, last_seen "
            "FROM devices WHERE id = ?",
            (device_id,),
        ).fetchone()
        return dict(row) if row else None


def get_device_for_user(device_id: str, owner_id: int) -> Optional[dict]:
    with _connect() as con:
        row = con.execute(
            "SELECT id, name, paired_at, last_seen, characteristics "
            "FROM devices WHERE id = ? AND owner_id = ?",
            (device_id, owner_id),
        ).fetchone()
        return dict(row) if row else None


def update_device_name(device_id: str, owner_id: int, name: str) -> bool:
    with _connect() as con:
        cur = con.execute(
            "UPDATE devices SET name = ? WHERE id = ? AND owner_id = ?",
            (name, device_id, owner_id),
        )
        return cur.rowcount > 0


def update_device(device_id: str, owner_id: int, name: str,
                  characteristics: Optional[str]) -> bool:
    """Update name + characteristics together (owner-scoped). Used by the
    self-register edit form."""
    with _connect() as con:
        cur = con.execute(
            "UPDATE devices SET name = ?, characteristics = ? "
            "WHERE id = ? AND owner_id = ?",
            (name, characteristics, device_id, owner_id),
        )
        return cur.rowcount > 0


def delete_device(device_id: str, owner_id: int) -> bool:
    with _connect() as con:
        cur = con.execute(
            "DELETE FROM devices WHERE id = ? AND owner_id = ?",
            (device_id, owner_id),
        )
        deleted = cur.rowcount > 0
        if deleted:
            con.execute("DELETE FROM device_peers WHERE device_id = ?",
                        (device_id,))
            con.execute("DELETE FROM device_commands WHERE device_id = ?",
                        (device_id,))
        return deleted


# ---------------------------------------------------------------------------
# Peer directory + queued commands (V5.43). The Android app used to read and
# write these two tables with the database token itself. The hub now does it
# on the device's behalf, limited to the device's own account, so no device
# needs that token. Same table shapes as PeerRegistry.kt / CommandQueue.kt.
# ---------------------------------------------------------------------------
PEER_STALE_SEC = 90


def publish_peer(device_id: str, hosts: list, port: int, ticket: str) -> None:
    """`hosts` are "ip:port" strings, dialled verbatim by the phone app."""
    with _connect() as con:
        con.execute(
            "INSERT INTO device_peers "
            "(device_id, hosts, port, ticket, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET hosts=excluded.hosts, "
            "port=excluded.port, ticket=excluded.ticket, "
            "updated_at=excluded.updated_at",
            (device_id, json.dumps(hosts), int(port), ticket,
             int(time.time())),
        )


def remove_peer(device_id: str) -> None:
    with _connect() as con:
        con.execute("DELETE FROM device_peers WHERE device_id = ?",
                    (device_id,))


def peers_for_owner(owner_id: int) -> list:
    """Fresh peer rows for ONE account's devices."""
    with _connect() as con:
        rows = con.execute(
            "SELECT p.device_id, p.hosts, p.port, p.ticket, p.updated_at "
            "FROM device_peers p JOIN devices d ON d.id = p.device_id "
            "WHERE d.owner_id = ? AND p.updated_at >= ?",
            (owner_id, int(time.time()) - PEER_STALE_SEC),
        ).fetchall()
    out = []
    for r in rows:
        try:
            hosts = json.loads(r["hosts"])
        except (TypeError, ValueError):
            continue
        out.append({"device_id": r["device_id"], "hosts": hosts,
                    "port": r["port"], "ticket": r["ticket"],
                    "updated_at": r["updated_at"]})
    return out


def enqueue_command(device_id: str, op: str, args: dict,
                    created_by: str) -> None:
    with _connect() as con:
        con.execute(
            "INSERT INTO device_commands "
            "(device_id, op, args_json, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (device_id, op, json.dumps(args), created_by, int(time.time())),
        )


def pending_commands(device_id: str, limit: int = 16) -> list:
    with _connect() as con:
        rows = con.execute(
            "SELECT id, op, args_json, created_at FROM device_commands "
            "WHERE device_id = ? AND executed_at IS NULL "
            "ORDER BY id ASC LIMIT ?",
            (device_id, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]


def finish_command(command_id: int, device_id: str,
                   result: Optional[str], error: Optional[str]) -> bool:
    with _connect() as con:
        cur = con.execute(
            "UPDATE device_commands SET executed_at = ?, result_json = ?, "
            "error = ? WHERE id = ? AND device_id = ? "
            "AND executed_at IS NULL",
            (int(time.time()), result, error, int(command_id), device_id),
        )
        return cur.rowcount > 0


def authenticate_device(device_id: str, token: str) -> Optional[dict]:
    """Return device row if (device_id, token) is valid, else None."""
    d = get_device(device_id)
    if d is None:
        return None
    if not secrets.compare_digest(d["token_hash"], hash_token(token)):
        return None
    return d


def touch_device(device_id: str) -> None:
    # last_seen is cosmetic and this fires on every WS message. In libSQL
    # replica mode a write needs the remote primary; if it's unreachable
    # we must NOT let that bubble up and tear down the agent connection
    # loop. Best-effort by design -- a missed last_seen update is
    # invisible to users; a dropped agent connection is not.
    try:
        with _connect() as con:
            con.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?",
                (int(time.time()), device_id),
            )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Pairing codes (10-minute lifetime)
# ---------------------------------------------------------------------------
PAIRING_TTL = 600


def create_pairing_code(user_id: int, device_name: Optional[str] = None) -> str:
    code = f"{secrets.randbelow(1_000_000):06d}"
    with _connect() as con:
        # Drop any unused codes for this user older than ttl, plus ensure no
        # collision (extremely unlikely with 10-min lifetime).
        con.execute(
            "DELETE FROM pairing_codes WHERE expires_at < ? OR (user_id = ? AND used = 0)",
            (int(time.time()), user_id),
        )
        con.execute(
            "INSERT INTO pairing_codes (code, user_id, device_name, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (code, user_id, device_name, int(time.time()) + PAIRING_TTL),
        )
    return code


def consume_pairing_code(code: str) -> Optional[dict]:
    """Return {user_id, device_name} if code is valid+unused; mark used."""
    now = int(time.time())
    with _connect() as con:
        row = con.execute(
            "SELECT user_id, device_name FROM pairing_codes "
            "WHERE code = ? AND used = 0 AND expires_at > ?",
            (code, now),
        ).fetchone()
        if not row:
            return None
        cur = con.execute(
            "UPDATE pairing_codes SET used = 1 WHERE code = ? AND used = 0",
            (code,),
        )
        if cur.rowcount == 0:
            return None
        return dict(row)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
# Default; the live value comes from the config store (Settings tab,
# V5.4). Kept as a module constant for back-compat with importers.
SESSION_TTL = 30 * 24 * 3600  # 30 days


def session_ttl() -> int:
    """Live session lifetime (seconds). Settings-tab tunable."""
    try:
        from .config import config
        return config.session_ttl()
    except Exception:
        return SESSION_TTL


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with _connect() as con:
        con.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (hash_token(token), user_id, now, now + session_ttl()),
        )
    return token


def lookup_session(token: str) -> Optional[int]:
    """Return user_id for a valid session token, else None."""
    with _connect() as con:
        row = con.execute(
            "SELECT user_id FROM sessions "
            "WHERE token_hash = ? AND expires_at > ?",
            (hash_token(token), int(time.time())),
        ).fetchone()
        return int(row["user_id"]) if row else None


def delete_session(token: str) -> None:
    with _connect() as con:
        con.execute(
            "DELETE FROM sessions WHERE token_hash = ?",
            (hash_token(token),),
        )


# ---------------------------------------------------------------------------
# Device locks (V5.3) -- a lease-based "this device is in use" mutex.
#
# Lease, not a hard lock: every holder must refresh before expires_at or
# the lock is considered free (so a closed tab / crashed browser releases
# in <= LOCK_TTL instead of wedging the device forever). Stored in the DB
# so it works cross-hub when hubs share a libSQL replica (V5.2); within a
# single hub it's effectively immediate.
#
# Holder is an opaque, server-derived per-(user,browser-session) id, so a
# user on two different browsers/devices gets two holders -> the second
# one is blocked, which is exactly the "in use elsewhere" behaviour.
# ---------------------------------------------------------------------------
# Default; live value from the config store (Settings tab, V5.4).
LOCK_TTL = 30  # seconds; the UI must heartbeat more often than this


def lock_ttl() -> int:
    """Live device-lock lease length (seconds). Settings-tab tunable."""
    try:
        from .config import config
        return config.lock_ttl()
    except Exception:
        return LOCK_TTL


def get_lock(device_id: str) -> Optional[dict]:
    """Current non-expired lock for a device, or None if free."""
    now = int(time.time())
    with _connect() as con:
        row = con.execute(
            "SELECT device_id, holder, label, acquired_at, expires_at "
            "FROM device_locks WHERE device_id = ? AND expires_at > ?",
            (device_id, now),
        ).fetchone()
        return dict(row) if row else None


def acquire_lock(device_id: str, holder: str, label: str,
                 *, force: bool = False, ttl: Optional[int] = None):
    """Try to acquire/refresh the lock.

    Returns (acquired: bool, lock: dict|None). acquired is True if
    `holder` now owns it (free, expired, already-mine, or force-stolen).
    If False, `lock` is the *other* holder's current lock so the caller
    can tell the user who's using it.

    Note: read-then-write without an explicit transaction. For this
    single-user / their-own-devices use case the race window is
    irrelevant -- worst case two acquirers both win for a split second
    and the loser's next refresh fails (holder mismatch), so the UI
    converges within one poll. Kept transaction-free so it's identical
    on the sqlite3 and libSQL backends.
    """
    if ttl is None:
        ttl = lock_ttl()
    now = int(time.time())
    with _connect() as con:
        row = con.execute(
            "SELECT holder, label, acquired_at, expires_at "
            "FROM device_locks WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        active = row is not None and row["expires_at"] > now
        if active and row["holder"] != holder and not force:
            return False, {
                "device_id": device_id,
                "holder": row["holder"],
                "label": row["label"],
                "acquired_at": row["acquired_at"],
                "expires_at": row["expires_at"],
            }
        exp = now + ttl
        con.execute(
            "INSERT INTO device_locks "
            "(device_id, holder, label, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "holder=excluded.holder, label=excluded.label, "
            "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
            (device_id, holder, label, now, exp),
        )
        return True, {
            "device_id": device_id, "holder": holder, "label": label,
            "acquired_at": now, "expires_at": exp,
        }


def refresh_lock(device_id: str, holder: str,
                 ttl: Optional[int] = None) -> bool:
    """Extend the lease. Returns False if the caller no longer holds it
    (someone force-stole it, or it expired and was retaken)."""
    if ttl is None:
        ttl = lock_ttl()
    now = int(time.time())
    with _connect() as con:
        cur = con.execute(
            "UPDATE device_locks SET expires_at = ? "
            "WHERE device_id = ? AND holder = ? AND expires_at > ?",
            (now + ttl, device_id, holder, now),
        )
        return cur.rowcount > 0


def release_lock(device_id: str, holder: str) -> None:
    """Release iff still held by this holder (don't yank someone else's)."""
    with _connect() as con:
        con.execute(
            "DELETE FROM device_locks WHERE device_id = ? AND holder = ?",
            (device_id, holder),
        )


def get_locks_for_user(owner_id: int) -> dict:
    """{device_id: lock-dict} for every non-expired lock on a user's
    devices. Drives the dashboard's busy badges."""
    now = int(time.time())
    with _connect() as con:
        rows = con.execute(
            "SELECT l.device_id, l.holder, l.label, l.expires_at "
            "FROM device_locks l JOIN devices d ON d.id = l.device_id "
            "WHERE d.owner_id = ? AND l.expires_at > ?",
            (owner_id, now),
        ).fetchall()
        return {r["device_id"]: dict(r) for r in rows}


# ---------------------------------------------------------------------------
# Theft Mode (V5.8)
# ---------------------------------------------------------------------------
def get_theft_state(device_id: str) -> Optional[dict]:
    with _connect() as con:
        row = con.execute(
            "SELECT device_id, armed, armed_at, armed_by, interval_s, "
            "opts, last_run FROM theft_state WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        return dict(row) if row else None


def set_theft_armed(device_id: str, armed: bool, *, by: Optional[int],
                    interval_s: int, opts: str) -> None:
    now = int(time.time())
    with _connect() as con:
        con.execute(
            "INSERT INTO theft_state "
            "(device_id, armed, armed_at, armed_by, interval_s, opts, last_run) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "armed=excluded.armed, armed_at=excluded.armed_at, "
            "armed_by=excluded.armed_by, interval_s=excluded.interval_s, "
            "opts=excluded.opts",
            (device_id, 1 if armed else 0, now if armed else None,
             by if armed else None, max(30, int(interval_s)), opts),
        )


def update_theft_last_run(device_id: str, ts: int) -> None:
    with _connect() as con:
        con.execute("UPDATE theft_state SET last_run = ? WHERE device_id = ?",
                    (ts, device_id))


def armed_devices() -> list:
    """[{device_id, owner_id, interval_s, opts, last_run}] for the loop."""
    with _connect() as con:
        rows = con.execute(
            "SELECT t.device_id, d.owner_id, t.interval_s, t.opts, t.last_run "
            "FROM theft_state t JOIN devices d ON d.id = t.device_id "
            "WHERE t.armed = 1",
        ).fetchall()
        return [dict(r) for r in rows]


def add_theft_media(device_id: str, owner_id: int, kind: str, *,
                    path: Optional[str], mime: Optional[str],
                    size: Optional[int], meta: Optional[str],
                    trigger: str) -> int:
    with _connect() as con:
        cur = con.execute(
            "INSERT INTO theft_media "
            "(device_id, owner_id, kind, created_at, path, mime, size, "
            " meta, trigger) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (device_id, owner_id, kind, int(time.time()), path, mime,
             size, meta, trigger),
        )
        return cur.lastrowid


def list_theft_media(device_id: str, owner_id: int, limit: int = 200) -> list:
    with _connect() as con:
        rows = con.execute(
            "SELECT id, kind, created_at, path, mime, size, meta, trigger "
            "FROM theft_media WHERE device_id = ? AND owner_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (device_id, owner_id, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]


# --- V5.10: account-wide rollups for the Theft Dashboard --------------------
def theft_states_for_user(owner_id: int) -> dict:
    """{device_id: {armed, armed_at, interval_s, opts, last_run}} for every
    device of this account that has a theft_state row."""
    with _connect() as con:
        rows = con.execute(
            "SELECT t.device_id, t.armed, t.armed_at, t.interval_s, "
            "t.opts, t.last_run FROM theft_state t "
            "JOIN devices d ON d.id = t.device_id WHERE d.owner_id = ?",
            (owner_id,),
        ).fetchall()
        return {r["device_id"]: dict(r) for r in rows}


def list_theft_media_all(owner_id: int, limit: int = 60,
                         kind: Optional[str] = None) -> list:
    """Newest captures across ALL the account's devices (feed)."""
    q = ("SELECT id, device_id, kind, created_at, path, mime, size, "
         "meta, trigger FROM theft_media WHERE owner_id = ?")
    params = [owner_id]
    if kind:
        q += " AND kind = ?"
        params.append(kind)
    q += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(int(limit))
    with _connect() as con:
        return [dict(r) for r in con.execute(q, tuple(params)).fetchall()]


def latest_location_per_device(owner_id: int) -> dict:
    """{device_id: media-row} = the newest kind='location' per device."""
    with _connect() as con:
        rows = con.execute(
            "SELECT id, device_id, created_at, meta FROM theft_media "
            "WHERE owner_id = ? AND kind = 'location' "
            "ORDER BY created_at DESC, id DESC",
            (owner_id,),
        ).fetchall()
    out: dict = {}
    for r in rows:
        if r["device_id"] not in out:
            out[r["device_id"]] = dict(r)
    return out


def last_capture_per_device(owner_id: int) -> dict:
    """{device_id: latest created_at} across all capture kinds."""
    with _connect() as con:
        rows = con.execute(
            "SELECT device_id, MAX(created_at) AS ts FROM theft_media "
            "WHERE owner_id = ? GROUP BY device_id",
            (owner_id,),
        ).fetchall()
        return {r["device_id"]: r["ts"] for r in rows}


def get_theft_media(media_id: int, owner_id: int) -> Optional[dict]:
    with _connect() as con:
        row = con.execute(
            "SELECT id, device_id, kind, created_at, path, mime, size, "
            "meta, trigger FROM theft_media WHERE id = ? AND owner_id = ?",
            (media_id, owner_id),
        ).fetchone()
        return dict(row) if row else None


def delete_theft_media(media_id: int, owner_id: int) -> Optional[dict]:
    """Delete a row (owner-scoped). Returns it so the caller can unlink
    the on-disk file."""
    row = get_theft_media(media_id, owner_id)
    if row is None:
        return None
    with _connect() as con:
        con.execute("DELETE FROM theft_media WHERE id = ? AND owner_id = ?",
                    (media_id, owner_id))
    return row


def prune_theft_media(device_id: str, keep: int) -> list:
    """Keep only the newest `keep` rows for a device; return the deleted
    rows' file paths so the caller can unlink them off-DB."""
    with _connect() as con:
        old = con.execute(
            "SELECT id, path FROM theft_media WHERE device_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT -1 OFFSET ?",
            (device_id, max(0, int(keep))),
        ).fetchall()
        paths = []
        for r in old:
            con.execute("DELETE FROM theft_media WHERE id = ?", (r["id"],))
            if r["path"]:
                paths.append(r["path"])
        return paths


# ---------------------------------------------------------------------------
# Audit log (V5.37) — who controlled / wrote / armed what, when, from which
# node. Append-only; reads are account-scoped. Recording is best-effort and
# must NEVER raise into the operation it records.
# ---------------------------------------------------------------------------
def record_audit(action: str, *, owner_id: Optional[int] = None,
                 actor_id: Optional[int] = None,
                 actor_name: Optional[str] = None,
                 device_id: Optional[str] = None,
                 detail: Optional[str] = None,
                 node_url: Optional[str] = None,
                 ok: bool = True) -> None:
    try:
        with _connect() as con:
            con.execute(
                "INSERT INTO audit_log (ts, owner_id, actor_id, actor_name, "
                "device_id, action, detail, node_url, ok) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(time.time()), owner_id, actor_id, actor_name, device_id,
                 action, (detail or "")[:300], node_url, 1 if ok else 0),
            )
    except Exception:
        pass  # auditing is best-effort; never break the audited action


def list_audit(owner_id: int, limit: int = 200) -> list:
    """Most-recent-first audit rows for one account."""
    limit = max(1, min(int(limit), 1000))
    with _connect() as con:
        rows = con.execute(
            "SELECT ts, actor_name, device_id, action, detail, node_url, ok "
            "FROM audit_log WHERE owner_id = ? ORDER BY ts DESC, id DESC "
            "LIMIT ?",
            (owner_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Account enrollment tokens (V5.9) — reusable, revocable, per-account.
# Replace per-hub pairing codes for headless/remote enrollment: one token
# enrolls any number of devices into the account, against any node.
# ---------------------------------------------------------------------------
def create_account_token(user_id: int, label: Optional[str] = None) -> str:
    """Mint a reusable enrollment token. Returns the plaintext ONCE
    (stored hashed, like device tokens)."""
    tok = secrets.token_urlsafe(32)
    with _connect() as con:
        con.execute(
            "INSERT INTO account_tokens (user_id, token_hash, label, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, hash_token(tok), (label or "").strip()[:60] or None,
             int(time.time())),
        )
    return tok


def list_account_tokens(user_id: int) -> list:
    with _connect() as con:
        rows = con.execute(
            "SELECT id, label, created_at, last_used FROM account_tokens "
            "WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def revoke_account_token(token_id: int, user_id: int) -> bool:
    with _connect() as con:
        cur = con.execute(
            "DELETE FROM account_tokens WHERE id = ? AND user_id = ?",
            (token_id, user_id),
        )
        return cur.rowcount > 0


def account_token_user(token: str) -> Optional[int]:
    """Return the owning user_id for a valid enrollment token, else None.
    Bumps last_used (best-effort)."""
    if not token:
        return None
    th = hash_token(token)
    with _connect() as con:
        row = con.execute(
            "SELECT id, user_id FROM account_tokens WHERE token_hash = ?",
            (th,),
        ).fetchone()
        if not row:
            return None
        try:
            con.execute("UPDATE account_tokens SET last_used = ? WHERE id = ?",
                        (int(time.time()), row["id"]))
        except Exception:
            pass
        return row["user_id"]


# ---------------------------------------------------------------------------
# Node endpoints (V5.9) — running servers heartbeat their reachable URL
# into the shared/replicated DB so agents discover where to connect
# instead of being handed a HUB_URL. "Hub" is just whichever node is up.
# ---------------------------------------------------------------------------
def publish_node_endpoint(url: str, label: Optional[str] = None) -> None:
    url = (url or "").strip().rstrip("/")
    if not url:
        return
    with _connect() as con:
        con.execute(
            "INSERT INTO node_endpoints (url, label, last_seen) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET "
            "label=excluded.label, last_seen=excluded.last_seen",
            (url, (label or "").strip()[:60] or None, int(time.time())),
        )


def list_node_endpoints(max_age: int = 120) -> list:
    """Fresh (heartbeated within max_age s) node URLs, newest first."""
    cutoff = int(time.time()) - max(30, int(max_age))
    with _connect() as con:
        rows = con.execute(
            "SELECT url, label, last_seen FROM node_endpoints "
            "WHERE last_seen >= ? ORDER BY last_seen DESC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]


# --- V5.14: device->node presence ------------------------------------------
# A device's live WebSocket lives in ONE node's in-memory registry. This
# table records which node currently holds it, so other nodes (sharing
# the replicated DB) can say "Online @ <node>" + deep-link control there
# instead of a misleading bare "Offline".
def publish_device_presence(device_id: str, node_url: str) -> None:
    node_url = (node_url or "").strip().rstrip("/")
    if not device_id or not node_url:
        return
    with _connect() as con:
        con.execute(
            "INSERT INTO device_presence (device_id, node_url, last_seen) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "node_url=excluded.node_url, last_seen=excluded.last_seen",
            (device_id, node_url, int(time.time())),
        )


def clear_device_presence(device_id: str, node_url: str) -> None:
    """Best-effort: only clear if WE were the recorded holder (don't
    stomp a presence row a newer connection on another node just set)."""
    node_url = (node_url or "").strip().rstrip("/")
    with _connect() as con:
        con.execute(
            "DELETE FROM device_presence WHERE device_id = ? AND node_url = ?",
            (device_id, node_url),
        )


def presence_for_user(owner_id: int, max_age: int = 90) -> dict:
    """{device_id: node_url} for this account's devices with a fresh
    presence heartbeat (live on some node)."""
    cutoff = int(time.time()) - max(45, int(max_age))
    with _connect() as con:
        rows = con.execute(
            "SELECT p.device_id, p.node_url FROM device_presence p "
            "JOIN devices d ON d.id = p.device_id "
            "WHERE d.owner_id = ? AND p.last_seen >= ?",
            (owner_id, cutoff),
        ).fetchall()
        return {r["device_id"]: r["node_url"] for r in rows}


def get_device_presence(device_id: str, max_age: int = 90) -> Optional[str]:
    cutoff = int(time.time()) - max(45, int(max_age))
    with _connect() as con:
        row = con.execute(
            "SELECT node_url FROM device_presence "
            "WHERE device_id = ? AND last_seen >= ?",
            (device_id, cutoff),
        ).fetchone()
        return row["node_url"] if row else None


def purge_expired() -> None:
    """Housekeeping: drop expired sessions, pairing codes, device locks,
    stale node endpoints and stale device presence (unseen for > 1 h)."""
    now = int(time.time())
    with _connect() as con:
        con.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        con.execute("DELETE FROM pairing_codes WHERE expires_at < ?", (now,))
        con.execute("DELETE FROM device_locks WHERE expires_at < ?", (now,))
        con.execute("DELETE FROM node_endpoints WHERE last_seen < ?",
                    (now - 3600,))
        con.execute("DELETE FROM device_presence WHERE last_seen < ?",
                    (now - 3600,))
        con.execute("DELETE FROM device_peers WHERE updated_at < ?",
                    (now - 3600,))
