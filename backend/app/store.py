"""SQLite: Plex servers and settings (managed from the dashboard), plus one
history row per server per minute for the bandwidth chart, viewing heatmap
and how long a server has been hot."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from .config import AppCfg, NetdataCfg, ServerCfg, env
from .secrets import SecretBox

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts INTEGER NOT NULL,
  server TEXT NOT NULL,
  online INTEGER NOT NULL,
  streams INTEGER NOT NULL,
  bandwidth_mbps REAL NOT NULL,
  cpu_pct REAL,
  net_out_mbps REAL,
  PRIMARY KEY (ts, server)
);
CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);
CREATE TABLE IF NOT EXISTS servers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  plex_url TEXT NOT NULL,
  token_enc TEXT,
  max_streams INTEGER NOT NULL DEFAULT 8,
  capacity_mbps REAL NOT NULL DEFAULT 1000,
  netdata_node TEXT,
  netdata_agent_url TEXT,
  machine_id TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  created INTEGER NOT NULL,
  owner_plex_id TEXT
);
CREATE TABLE IF NOT EXISTS plex_accounts (
  plex_id TEXT PRIMARY KEY,
  username TEXT,
  title TEXT,
  email TEXT,
  token_enc TEXT NOT NULL,
  created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS users (
  plex_id TEXT PRIMARY KEY,
  username TEXT,
  title TEXT,
  email TEXT,
  thumb TEXT,
  shared INTEGER NOT NULL DEFAULT 0,
  is_owner INTEGER NOT NULL DEFAULT 0,
  sections TEXT,
  disabled INTEGER NOT NULL DEFAULT 0,
  first_seen INTEGER,
  last_seen INTEGER,
  last_login INTEGER,
  servers TEXT
);
CREATE INDEX IF NOT EXISTS users_username ON users (username COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS plays (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  server TEXT NOT NULL,
  session_key TEXT,
  user_id TEXT,
  username TEXT,
  rating_key TEXT,
  art TEXT,
  title TEXT,
  subtitle TEXT,
  kind TEXT,
  device TEXT,
  player TEXT,
  platform TEXT,
  location TEXT,
  method TEXT,
  resolution TEXT,
  started_at INTEGER NOT NULL,
  last_seen INTEGER NOT NULL,
  stopped_at INTEGER,
  watched_sec INTEGER NOT NULL DEFAULT 0,
  progress_pct INTEGER,
  duration_min INTEGER,
  source TEXT NOT NULL DEFAULT 'live',
  UNIQUE (server, session_key, rating_key, started_at)
);
CREATE INDEX IF NOT EXISTS plays_user ON plays (user_id, started_at DESC);
CREATE TABLE IF NOT EXISTS server_aliases (
  old_name TEXT PRIMARY KEY,
  server_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS plays_open ON plays (stopped_at);
CREATE TABLE IF NOT EXISTS local_admins (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  pw_hash TEXT NOT NULL,
  created INTEGER NOT NULL,
  last_login INTEGER
);
CREATE TABLE IF NOT EXISTS auth_sessions (
  token_hash TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  subject TEXT NOT NULL,
  created INTEGER NOT NULL,
  expires INTEGER NOT NULL
);
"""

SECRET_SETTINGS = {"push_vapid_private", "netdata_token", "plex_account_token", "stripe_key", "seerr_key", "media_secret",
                   "radarr_key", "sonarr_key", "radarr4k_key", "sonarr4k_key", "signup_stripe_key"}
SERVER_FIELDS = ("name", "plex_url", "max_streams", "capacity_mbps", "netdata_node", "netdata_agent_url", "machine_id", "enabled", "owner_plex_id")


class Store:
    def __init__(self, path: str, box: SecretBox):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(users)")}
        if "servers" not in cols:  # added after the first users release
            self.db.execute("ALTER TABLE users ADD COLUMN servers TEXT")
            self.db.commit()
        for col in ("source", "emby_id"):  # Emby members (emby.py): source "emby", NULL means Plex
            if col not in cols:
                self.db.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
                self.db.commit()
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(servers)")}
        if "owner_plex_id" not in cols:  # one Plex account per server
            self.db.execute("ALTER TABLE servers ADD COLUMN owner_plex_id TEXT")
            self.db.commit()
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(plays)")}
        if "server_id" not in cols:  # plays follow the server, not its name (servers get renamed or re-added)
            self.db.execute("ALTER TABLE plays ADD COLUMN server_id INTEGER")
            self.db.commit()
        for col, typ in (("parent_key", "TEXT"), ("season", "INTEGER"), ("tmdb_id", "INTEGER")):
            if col not in cols:  # Unwatched cleanup matches plays to requested titles by these (cleanup.py)
                self.db.execute(f"ALTER TABLE plays ADD COLUMN {col} {typ}")
                self.db.commit()
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(samples)")}
        if "server_id" not in cols:  # the minute history follows the server, not its name (Glenn's pick O3A)
            self.db.execute("ALTER TABLE samples ADD COLUMN server_id INTEGER")
            self.db.commit()
        self.db.execute("CREATE INDEX IF NOT EXISTS samples_server_ts ON samples (server_id, ts)")
        self.db.execute("CREATE INDEX IF NOT EXISTS plays_server_item ON plays (server_id, rating_key)")
        self.db.execute("CREATE INDEX IF NOT EXISTS plays_started ON plays (started_at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS plays_title ON plays (title COLLATE NOCASE, started_at)")
        self.db.commit()
        self.box = box
        self.lock = threading.Lock()
        self._seed_aliases()
        self.link_plays()

    # ---------- servers by id: old names and machine ids ----------
    # Glenn's servers changed IP and were re-added under new names in Nov 2026. Their old plays still say
    # the old name; these point each old name at the server it is now. Seeded once, only for ids that exist.
    FIRST_ALIASES = {"Orion": 14, "Beta": 13, "Atlas": 9, "Red": 12, "Galaxy": 11}

    def _seed_aliases(self) -> None:
        if self.db.execute("SELECT 1 FROM settings WHERE key = 'server_aliases_seeded'").fetchone():
            return
        ids = {r["id"] for r in self.db.execute("SELECT id FROM servers")}
        with self.lock:
            for old, sid in self.FIRST_ALIASES.items():
                if sid in ids:
                    self.db.execute("INSERT OR IGNORE INTO server_aliases (old_name, server_id) VALUES (?, ?)", (old, sid))
            self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('server_aliases_seeded', '1')")
            self.db.commit()

    def link_plays(self) -> int:
        """Give plays (and minute history) saved without a server id one: first by an old name in server_aliases,
        then by a current server name. The name columns are left alone, as the record of what it was called then."""
        with self.lock:
            for table in ("samples",):
                self.db.execute(f"UPDATE {table} SET server_id = (SELECT server_id FROM server_aliases WHERE old_name = {table}.server) "
                                f"WHERE server_id IS NULL AND server IN (SELECT old_name FROM server_aliases)")
                self.db.execute(f"UPDATE {table} SET server_id = (SELECT id FROM servers WHERE servers.name = {table}.server) "
                                f"WHERE server_id IS NULL AND server IN (SELECT name FROM servers)")
            a = self.db.execute("UPDATE plays SET server_id = (SELECT server_id FROM server_aliases WHERE old_name = plays.server) "
                                "WHERE server_id IS NULL AND server IN (SELECT old_name FROM server_aliases)").rowcount
            b = self.db.execute("UPDATE plays SET server_id = (SELECT id FROM servers WHERE servers.name = plays.server) "
                                "WHERE server_id IS NULL AND server IN (SELECT name FROM servers)").rowcount
            self.db.commit()
        return a + b

    def aliases(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT old_name, server_id FROM server_aliases ORDER BY old_name")]

    def set_alias(self, old_name: str, server_id: int) -> None:
        with self.lock:
            self.db.execute("INSERT INTO server_aliases (old_name, server_id) VALUES (?, ?) "
                            "ON CONFLICT(old_name) DO UPDATE SET server_id = excluded.server_id", (old_name, int(server_id)))
            self.db.commit()

    def move_history(self, from_id: int, to_id: int) -> int:
        """Everything that pointed at one server id now points at another (a deleted or re-added server)."""
        with self.lock:
            n = self.db.execute("UPDATE plays SET server_id = ? WHERE server_id = ?", (int(to_id), int(from_id))).rowcount
            self.db.execute("UPDATE samples SET server_id = ? WHERE server_id = ?", (int(to_id), int(from_id)))
            self.db.execute("UPDATE server_aliases SET server_id = ? WHERE server_id = ?", (int(to_id), int(from_id)))
            self.db.commit()
        return n

    def remember_machine(self, server_id: int, machine_id: str | None) -> int | None:
        """Note which Plex machine a server id is. Returns the earlier id this machine had, if it had another."""
        if not machine_id:
            return None
        key = "machine:" + machine_id
        r = self.db.execute("SELECT server_id FROM server_aliases WHERE old_name = ?", (key,)).fetchone()
        before = int(r["server_id"]) if r and int(r["server_id"]) != int(server_id) else None
        self.set_alias(key, server_id)
        return before

    # ---------- linked Plex accounts (each owns one or more servers) ----------
    def list_accounts(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT plex_id, username, title, email, created FROM plex_accounts ORDER BY created")]

    def account_tokens(self) -> list[tuple[dict, str]]:
        out = []
        for r in self.db.execute("SELECT * FROM plex_accounts ORDER BY created"):
            tok = self.box.open(r["token_enc"])
            if tok:
                out.append(({k: r[k] for k in ("plex_id", "username", "title", "email")}, tok))
        return out

    def save_account(self, info: dict, token: str) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO plex_accounts (plex_id, username, title, email, token_enc, created) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(plex_id) DO UPDATE SET username = excluded.username, title = excluded.title, email = excluded.email, token_enc = excluded.token_enc",
                (str(info["id"]), info.get("username"), info.get("title"), info.get("email"), self.box.seal(token), int(time.time())),
            )
            self.db.commit()

    def update_account_info(self, info: dict) -> None:
        with self.lock:
            self.db.execute("UPDATE plex_accounts SET username = ?, title = ?, email = ? WHERE plex_id = ?",
                            (info.get("username"), info.get("title"), info.get("email"), str(info["id"])))
            self.db.commit()

    def delete_account(self, plex_id: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM plex_accounts WHERE plex_id = ?", (plex_id,))
            self.db.commit()

    # ---------- settings ----------
    # Settings are kept in memory (Glenn's pick H2A, Nov 15 2026): every request, a stylesheet included, used to read
    # several of them (sections, the media site for the security header) and decrypt the media secret. They are read
    # once, changed in memory whenever this process saves one, and read again after SETTINGS_TTL seconds in case
    # something outside this process (python -m app.tools...) changed the database.
    SETTINGS_TTL = 60

    def _settings_now(self) -> dict[str, str | None]:
        now = time.monotonic()
        cache = getattr(self, "_settings", None)
        if cache is None or now - self._settings_at > self.SETTINGS_TTL:
            with self.lock:
                cache = {r["key"]: r["value"] for r in self.db.execute("SELECT key, value FROM settings")}
            self._settings, self._settings_at = cache, now
        return cache

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        raw = self._settings_now().get(key)
        if raw in (None, ""):
            return default
        if key not in SECRET_SETTINGS:
            return raw
        opened = getattr(self, "_opened", None)
        if opened is None:
            opened = self._opened = {}
        hit = opened.get(key)
        if hit and hit[0] == raw:
            return hit[1]
        value = self.box.open(raw)
        opened[key] = (raw, value)
        return value

    def set_setting(self, key: str, value: str | None) -> None:
        stored = self.box.seal(value) if key in SECRET_SETTINGS else value
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, stored))
            self.db.commit()
            cache = getattr(self, "_settings", None)
            if cache is not None:
                cache[key] = stored
            getattr(self, "_opened", {}).pop(key, None)

    def forget_settings(self) -> None:
        """Read every setting from the database again on the next use."""
        self._settings = None

    # ---------- servers ----------
    def list_servers(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM servers ORDER BY id")]

    def get_server(self, server_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
        return dict(r) if r else None

    def add_server(self, data: dict, token: str | None) -> int:
        cols = [f for f in SERVER_FIELDS if f in data]
        with self.lock:
            cur = self.db.execute(
                f"INSERT INTO servers ({', '.join(cols)}, token_enc, created) VALUES ({', '.join('?' * len(cols))}, ?, ?)",
                [data[c] for c in cols] + [self.box.seal(token), int(time.time())],
            )
            self.db.commit()
            return int(cur.lastrowid)

    def update_server(self, server_id: int, data: dict, token: str | None = None) -> None:
        cols = [f for f in SERVER_FIELDS if f in data]
        sets = [f"{c} = ?" for c in cols]
        vals = [data[c] for c in cols]
        if token:
            sets.append("token_enc = ?")
            vals.append(self.box.seal(token))
        if not sets:
            return
        with self.lock:
            self.db.execute(f"UPDATE servers SET {', '.join(sets)} WHERE id = ?", vals + [server_id])
            self.db.commit()

    def delete_server(self, server_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM servers WHERE id = ?", (server_id,))
            self.db.commit()

    # ---------- runtime config ----------
    def app_config(self) -> AppCfg:
        servers = [
            ServerCfg(
                id=r["id"], name=r["name"], plex_url=r["plex_url"], token=self.box.open(r["token_enc"]),
                max_streams=r["max_streams"], capacity_mbps=r["capacity_mbps"], netdata_node=r["netdata_node"],
                netdata_agent_url=r["netdata_agent_url"], enabled=bool(r["enabled"]),
            )
            for r in self.list_servers()
        ]
        nd = NetdataCfg(
            base_url=env("NETDATA_CLOUD_URL", "https://app.netdata.cloud"),
            mode=self.get_setting("netdata_mode", env("NETDATA_MODE", "off")),
            token=self.get_setting("netdata_token", env("NETDATA_TOKEN")),
            space_id=self.get_setting("netdata_space_id", env("NETDATA_SPACE_ID")),
            room_id=self.get_setting("netdata_room_id", env("NETDATA_ROOM_ID")),
            cpu_context=self.get_setting("netdata_cpu_context", "system.cpu"),
            net_context=self.get_setting("netdata_net_context", "system.net"),
            net_out_dimension=self.get_setting("netdata_net_out_dimension", "sent"),
        )
        return AppCfg(
            servers=servers, netdata=nd,
            hot_cpu_pct=float(self.get_setting("hot_cpu_pct", "85")),
            sample_mode=env("SAMPLE_MODE", "auto"),
        )

    # ---------- history ----------
    def write_minute(self, rows: list[dict], ts: int | None = None) -> None:
        ts = ts or int(time.time()) // 60 * 60
        with self.lock:
            self.db.executemany(
                "INSERT OR REPLACE INTO samples (ts, server, online, streams, bandwidth_mbps, cpu_pct, net_out_mbps, server_id) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [(ts, r["server"], int(r["online"]), r["streams"], r["bandwidth_mbps"], r.get("cpu_pct"), r.get("net_out_mbps"),
                  r.get("server_id")) for r in rows],
            )
            self.db.commit()

    def prune(self, days: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM samples WHERE ts < ?", (int(time.time()) - days * 86400,))
            self.db.commit()

    def bandwidth_last_hour(self, servers: list[int] | None = None) -> list[dict]:
        """Total bandwidth per minute, last hour. `servers`: server ids (renaming a server keeps its history)."""
        since = int(time.time()) - 3600
        q = "SELECT ts, SUM(bandwidth_mbps) AS v FROM samples WHERE ts >= ?"
        args: list = [since]
        if servers:
            q += f" AND server_id IN ({','.join('?' * len(servers))})"
            args += [int(x) for x in servers]
        cur = self.db.execute(q + " GROUP BY ts ORDER BY ts", args)
        return [{"minute": time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(r["ts"])), "mbps": round(r["v"] or 0, 1)} for r in cur]

    def bandwidth_daily(self, servers: list[int] | None = None, tz_offset_min: int = 0, days: int = 7) -> list[dict]:
        """Peak total bandwidth (all servers, per minute) for each of the last `days` days in the
        viewer's time zone, today included, oldest first. Days with no history have no peak."""
        off = tz_offset_min * 60
        today = (int(time.time()) + off) // 86400
        first = today - (days - 1)
        q = "SELECT ts, SUM(bandwidth_mbps) AS v FROM samples WHERE ts >= ?"
        args: list = [first * 86400 - off]
        if servers:
            q += f" AND server_id IN ({','.join('?' * len(servers))})"
            args += [int(x) for x in servers]
        best: dict[int, tuple[float, int]] = {}
        for r in self.db.execute(q + " GROUP BY ts", args):
            d, v = (r["ts"] + off) // 86400, float(r["v"] or 0)
            if d not in best or v > best[d][0]:
                best[d] = (v, r["ts"])
        out = []
        for d in range(first, today + 1):
            v, ts = best.get(d, (None, None))
            out.append({"day": time.strftime("%Y-%m-%d", time.gmtime(d * 86400)), "today": d == today,
                        "peak_mbps": round(v, 1) if v is not None else None,
                        "peak_at": time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(ts)) if ts is not None else None})
        return out

    def viewing_week(self, tz_offset_min: int = 0) -> list[dict]:
        """Peak concurrent streams per weekday and hour over the last 7 days (in the viewer's time zone)."""
        since = int(time.time()) - 7 * 86400
        cur = self.db.execute("SELECT ts, SUM(streams) AS n FROM samples WHERE ts >= ? GROUP BY ts", (since,))
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        grid = {(d, h): 0 for d in days for h in range(24)}
        for r in cur:
            t = time.gmtime(r["ts"] + tz_offset_min * 60)
            key = (days[t.tm_wday], t.tm_hour)
            grid[key] = max(grid[key], int(r["n"] or 0))
        return [{"day": d, "hour": h, "streams": grid[(d, h)]} for d in days for h in range(24)]

    def hot_minutes(self, server_id: int, threshold: float) -> int:
        """Consecutive most-recent minutes at or above the CPU threshold."""
        n = 0
        for r in self.db.execute("SELECT cpu_pct FROM samples WHERE server_id = ? ORDER BY ts DESC LIMIT 240", (int(server_id),)):
            if r["cpu_pct"] is None or r["cpu_pct"] < threshold:
                break
            n += 1
        return n

    def history_minutes(self) -> int:
        r = self.db.execute("SELECT COUNT(DISTINCT ts) AS n FROM samples WHERE ts >= ?", (int(time.time()) - 7 * 86400,)).fetchone()
        return int(r["n"] or 0)


class Directory:
    """Plex users, playback history, local admin logins and login sessions."""

    def __init__(self, store: Store):
        self.s = store
        self.db = store.db
        self.lock = store.lock

    # ---------- users ----------
    def upsert_user(self, u: dict, *, shared: bool | None = None, is_owner: bool | None = None, seen: bool = False) -> None:
        if not u.get("id"):
            return
        now = int(time.time())
        with self.lock:
            row = self.db.execute("SELECT plex_id FROM users WHERE plex_id = ?", (u["id"],)).fetchone()
            if row is None:
                self.db.execute(
                    "INSERT INTO users (plex_id, username, title, email, thumb, shared, is_owner, first_seen, last_seen, servers) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (u["id"], u.get("username"), u.get("title"), u.get("email"), u.get("thumb"), int(bool(shared)), int(bool(is_owner)), now, now if seen else None,
                     json.dumps(sorted(set(u["servers"]))) if u.get("servers") is not None else None),
                )
            else:
                sets, vals = [], []
                for k in ("username", "title", "email", "thumb"):
                    if u.get(k):
                        sets.append(f"{k} = ?")
                        vals.append(u[k])
                if shared is not None:
                    sets.append("shared = ?"); vals.append(int(shared))
                if is_owner is not None:
                    sets.append("is_owner = ?"); vals.append(int(is_owner))
                if seen:
                    sets.append("last_seen = ?"); vals.append(now)
                if u.get("servers") is not None:
                    sets.append("servers = ?"); vals.append(json.dumps(sorted(set(u["servers"]))))
                if sets:
                    self.db.execute(f"UPDATE users SET {', '.join(sets)} WHERE plex_id = ?", vals + [u["id"]])
            self.db.commit()

    def upsert_emby_user(self, member: str, emby_id: str, name: str | None, email: str | None, seen: bool = False) -> None:
        """An Emby member (emby.py), kept under their member id. Name and email follow Emby on every sign-in;
        seen: they are playing something now (emby_plays.py)."""
        now = int(time.time())
        with self.lock:
            self.db.execute(
                "INSERT INTO users (plex_id, username, title, email, shared, is_owner, first_seen, last_seen, servers, source, emby_id) "
                "VALUES (?,?,?,?,0,0,?,?,?, 'emby', ?) ON CONFLICT(plex_id) DO UPDATE SET username = COALESCE(excluded.username, users.username), "
                "title = COALESCE(excluded.title, users.title), email = COALESCE(excluded.email, users.email), source = 'emby', "
                "emby_id = excluded.emby_id, last_seen = COALESCE(excluded.last_seen, users.last_seen)",
                (member, name, name, email, now, now if seen else None, '["Emby"]', emby_id),
            )
            self.db.commit()

    def import_emby_play(self, rec: dict) -> bool:
        """A play from Emby's activity log (emby_plays.py). False when it is already here."""
        with self.lock:
            cur = self.db.execute(
                """INSERT OR IGNORE INTO plays (server, session_key, user_id, username, rating_key, art, title, subtitle, kind, device,
                   resolution, started_at, last_seen, stopped_at, watched_sec, progress_pct, duration_min, parent_key, season, tmdb_id, source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'emby')""",
                (rec["server"], rec["session_key"], rec["user_id"], rec.get("username"), rec["rating_key"], rec.get("art"), rec.get("title"),
                 rec.get("subtitle"), rec.get("kind"), rec.get("device"), rec.get("resolution"), rec["started_at"], rec["stopped_at"],
                 rec["stopped_at"], rec.get("watched_sec") or 0, rec.get("progress_pct"), rec.get("duration_min"),
                 rec.get("parent_key") or None, rec.get("season"), rec.get("tmdb_id")),
            )
            self.db.commit()
            return cur.rowcount > 0

    def saw_user(self, plex_id: str, name: str | None, thumb: str | None) -> None:
        """Seen streaming: add the user if new, otherwise only fill blanks and update last_seen."""
        now = int(time.time())
        with self.lock:
            self.db.execute(
                "INSERT INTO users (plex_id, username, title, thumb, shared, is_owner, first_seen, last_seen) VALUES (?,?,?,?,0,0,?,?) "
                "ON CONFLICT(plex_id) DO UPDATE SET last_seen = excluded.last_seen, "
                "title = COALESCE(NULLIF(users.title, ''), excluded.title), username = COALESCE(NULLIF(users.username, ''), excluded.username), "
                "thumb = COALESCE(NULLIF(users.thumb, ''), excluded.thumb)",
                (plex_id, name, name, thumb, now, now),
            )
            self.db.commit()

    def add_user_server(self, plex_id: str, server: str) -> None:
        """Remember a server this person uses (keeps the ones already known)."""
        with self.lock:
            r = self.db.execute("SELECT servers FROM users WHERE plex_id = ?", (plex_id,)).fetchone()
            if r is None:
                return
            have = set(json.loads(r["servers"] or "[]"))
            if server in have:
                return
            have.add(server)
            self.db.execute("UPDATE users SET servers = ? WHERE plex_id = ?", (json.dumps(sorted(have)), plex_id))
            self.db.commit()

    def get_user(self, plex_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM users WHERE plex_id = ?", (plex_id,)).fetchone()
        return dict(r) if r else None

    def owner(self) -> dict | None:
        """The server owner, only when there is exactly one (several servers can have different owners)."""
        rs = self.db.execute("SELECT * FROM users WHERE is_owner = 1 LIMIT 2").fetchall()
        return dict(rs[0]) if len(rs) == 1 else None

    def find_user_by_email(self, email: str) -> dict | None:
        r = self.db.execute("SELECT * FROM users WHERE lower(email) = lower(?)", (email,)).fetchone()
        return dict(r) if r else None

    def set_user_access(self, plex_id: str, *, sections: list[str] | None = None, use_defaults: bool = False, disabled: bool | None = None) -> None:
        """sections: custom list for this user; use_defaults: clear the custom list."""
        import json
        with self.lock:
            if use_defaults:
                self.db.execute("UPDATE users SET sections = NULL WHERE plex_id = ?", (plex_id,))
            elif sections is not None:
                self.db.execute("UPDATE users SET sections = ? WHERE plex_id = ?", (json.dumps(sections), plex_id))
            if disabled is not None:
                self.db.execute("UPDATE users SET disabled = ? WHERE plex_id = ?", (int(disabled), plex_id))
            self.db.commit()

    def search_users(self, q: str, limit: int = 50) -> list[dict]:
        like = f"%{q.strip()}%"
        since = int(time.time()) - 30 * 86400
        cur = self.db.execute(
            """SELECT u.*, (SELECT COUNT(*) FROM plays p WHERE p.user_id = u.plex_id) AS plays,
                      (SELECT COUNT(*) FROM plays p WHERE p.user_id = u.plex_id AND p.started_at >= ?) AS plays_30d,
                      (SELECT MAX(p.started_at) FROM plays p WHERE p.user_id = u.plex_id) AS last_play
               FROM users u
               WHERE (? = '%%' OR u.username LIKE ? OR u.title LIKE ? OR u.email LIKE ?)
               ORDER BY COALESCE(last_play, u.last_seen, 0) DESC, u.username COLLATE NOCASE
               LIMIT ?""",
            (since, like, like, like, like, limit),
        )
        return [dict(r) for r in cur]

    def user_stats(self, plex_id: str) -> dict:
        since = int(time.time()) - 30 * 86400
        r = self.db.execute(
            "SELECT COUNT(*) AS plays, COALESCE(SUM(watched_sec), 0) AS sec, MAX(started_at) AS last_play FROM plays WHERE user_id = ? AND started_at >= ?",
            (plex_id, since),
        ).fetchone()
        total = self.db.execute("SELECT COUNT(*) AS n FROM plays WHERE user_id = ?", (plex_id,)).fetchone()["n"]
        top = [dict(x) for x in self.db.execute(
            "SELECT title, COUNT(*) AS plays FROM plays WHERE user_id = ? AND started_at >= ? GROUP BY title ORDER BY plays DESC, MAX(started_at) DESC LIMIT 3",
            (plex_id, since),
        )]
        servers = [x["server"] for x in self.db.execute(
            "SELECT COALESCE(s.name, p.server) AS server, COUNT(*) AS n FROM plays p LEFT JOIN servers s ON s.id = p.server_id "
            "WHERE p.user_id = ? GROUP BY COALESCE(s.name, p.server) ORDER BY n DESC", (plex_id,))]
        return {"plays_30d": r["plays"], "hours_30d": round((r["sec"] or 0) / 3600, 1), "plays_total": total,
                "last_play": r["last_play"], "top_titles": top, "servers": servers}

    def watch_profile(self, plex_id: str, tz_min: int = 0, days: int = 30, now: float | None = None) -> dict:
        """Users page, Viewing habits: every play of one person summed up, plus hours per local day for the last
        `days` days, most watched titles and devices over the same days, and how often they needed a transcode."""
        now = int(now or time.time())
        off = tz_min * 60
        today = (now + off) // 86400
        since = (today - days + 1) * 86400 - off   # local midnight, days-1 days ago
        with self.lock:
            tot = self.db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(watched_sec), 0) AS sec, MIN(started_at) AS first, MAX(started_at) AS last, "
                                  "SUM(CASE WHEN method = 'Transcode' THEN 1 ELSE 0 END) AS tc FROM plays WHERE user_id = ?", (plex_id,)).fetchone()
            recent = [dict(r) for r in self.db.execute(
                "SELECT title, kind, device, platform, started_at, COALESCE(watched_sec, 0) AS sec FROM plays WHERE user_id = ? AND started_at >= ?",
                (plex_id, since))]
        per_day = [0] * days
        tops: dict[str, dict] = {}
        devs: dict[tuple, dict] = {}
        for r in recent:
            i = (r["started_at"] + off) // 86400 - (today - days + 1)
            if 0 <= i < days:
                per_day[i] += r["sec"]
            t = tops.setdefault(r["title"] or "Unknown", {"title": r["title"] or "Unknown", "kind": r["kind"], "plays": 0, "sec": 0})
            t["plays"] += 1; t["sec"] += r["sec"]
            k = (r["device"] or "Unknown device", r["platform"] or "")
            d = devs.setdefault(k, {"device": k[0], "platform": k[1], "plays": 0})
            d["plays"] += 1
        first_day = (today - days + 1) * 86400
        return {
            "plays": tot["n"], "hours": round(tot["sec"] / 3600, 1), "first_play": tot["first"], "last_play": tot["last"],
            "transcode_pct": round(100 * (tot["tc"] or 0) / tot["n"]) if tot["n"] else None,
            "days": [{"date": time.strftime("%Y-%m-%d", time.gmtime(first_day + i * 86400)), "hours": round(s / 3600, 2)} for i, s in enumerate(per_day)],
            "hours_window": round(sum(per_day) / 3600, 1), "plays_window": len(recent),
            "top": [{"title": t["title"], "kind": t["kind"], "plays": t["plays"], "hours": round(t["sec"] / 3600, 1)}
                    for t in sorted(tops.values(), key=lambda t: (t["sec"], t["plays"]), reverse=True)[:5]],
            "devices": sorted(devs.values(), key=lambda d: d["plays"], reverse=True)[:4],
        }

    def user_requests(self, plex_id: str, limit: int = 20) -> tuple[list[dict], int]:
        """What this person asked for through the site (request_log), newest first, and how many in all."""
        with self.lock:
            try:
                rows = [dict(r) for r in self.db.execute(
                    "SELECT at, media_type, tmdb_id, title, year, poster, seasons, is4k, status, ended, ended_at, source FROM request_log "
                    "WHERE who_id = ? ORDER BY at DESC LIMIT ?", (plex_id, max(1, min(limit, 100))))]
                n = self.db.execute("SELECT COUNT(*) AS n FROM request_log WHERE who_id = ?", (plex_id,)).fetchone()["n"]
            except sqlite3.OperationalError:   # no request_log yet (Seerr never connected)
                return [], 0
        return rows, n

    def user_activity(self, plex_id: str, limit: int = 20) -> tuple[list[dict], int]:
        """What this person did on the streaming site (activity_log: sign-ins, searches, pages), newest first."""
        with self.lock:
            try:
                rows = [dict(r) for r in self.db.execute(
                    "SELECT at, type, label, detail, device, source FROM activity_log WHERE who_id = ? AND who_kind IN ('plex', 'emby') "
                    "ORDER BY at DESC, id DESC LIMIT ?", (plex_id, max(1, min(limit, 100))))]
                n = self.db.execute("SELECT COUNT(*) AS n FROM activity_log WHERE who_id = ? AND who_kind IN ('plex', 'emby')",
                                    (plex_id,)).fetchone()["n"]
            except sqlite3.OperationalError:
                return [], 0
        return rows, n

    def history(self, plex_id: str, before: int | None = None, limit: int = 50) -> list[dict]:
        before = before or 2**62
        cur = self.db.execute(
            "SELECT * FROM plays WHERE user_id = ? AND started_at < ? ORDER BY started_at DESC LIMIT ?",
            (plex_id, before, max(1, min(limit, 200))),
        )
        return [dict(r) for r in cur]

    # ---------- one title's plays (the name on a stream card opens this) ----------
    @staticmethod
    def _title_where(title: str, kind: str | None, year: str | None, episode: str | None, user_id: str | None) -> tuple[str, list]:
        """Plays of one show or movie on every server. A title is matched by name: Plex item ids differ per server.
        A movie is also matched by year when the play has one, so a remake is not mixed in with the original."""
        where, args = ["title = ? COLLATE NOCASE"], [title]
        if kind == "Movie":
            where.append("kind = 'Movie'")
            if year:
                where.append("(subtitle = ? OR subtitle IS NULL OR subtitle = '')")
                args.append(str(year))
        elif kind:
            where.append("kind = ?")
            args.append(kind)
            if episode:
                where.append("subtitle = ?")
                args.append(episode)
        if user_id is not None:
            where.append("user_id = ?")
            args.append(user_id)
        return " AND ".join(where), args

    def title_history(self, title: str, kind: str | None = None, year: str | None = None, episode: str | None = None,
                      user_id: str | None = None, before: int | None = None, limit: int = 50) -> list[dict]:
        where, args = self._title_where(title, kind, year, episode, user_id)
        cur = self.db.execute(f"SELECT * FROM plays WHERE {where} AND started_at < ? ORDER BY started_at DESC LIMIT ?",
                              (*args, before or 2**62, max(1, min(limit, 200))))
        return [dict(r) for r in cur]

    def title_stats(self, title: str, kind: str | None = None, year: str | None = None, episode: str | None = None,
                    user_id: str | None = None) -> dict:
        where, args = self._title_where(title, kind, year, episode, user_id)
        r = self.db.execute(f"SELECT COUNT(*) AS plays, COUNT(DISTINCT COALESCE(user_id, username)) AS people, COALESCE(SUM(watched_sec), 0) AS sec, "
                            f"MIN(started_at) AS first_play, MAX(started_at) AS last_play, COUNT(DISTINCT subtitle) AS parts FROM plays WHERE {where}", args).fetchone()
        return {"plays": r["plays"], "people": r["people"], "hours": round((r["sec"] or 0) / 3600, 1), "first_play": r["first_play"],
                "last_play": r["last_play"], "episodes": r["parts"] if kind and kind != "Movie" and not episode else None}

    # ---------- playback tracking ----------
    def starts_since(self, ts: int) -> int:
        """Live streams that started at or after ts (the globe card's "started in the last hour")."""
        r = self.db.execute("SELECT COUNT(*) FROM plays WHERE source = 'live' AND started_at >= ?", (int(ts),)).fetchone()
        return int(r[0]) if r else 0

    def open_play(self, server: str, session_key: str, rating_key: str) -> dict | None:
        r = self.db.execute(
            "SELECT * FROM plays WHERE server = ? AND session_key = ? AND rating_key = ? AND stopped_at IS NULL ORDER BY started_at DESC LIMIT 1",
            (server, session_key, rating_key),
        ).fetchone()
        return dict(r) if r else None

    def start_play(self, row: dict, art: str | None, now: int) -> int:
        with self.lock:
            cur = self.db.execute(
                """INSERT INTO plays (server, server_id, session_key, user_id, username, rating_key, art, title, subtitle, kind, device, player,
                   platform, location, method, resolution, started_at, last_seen, progress_pct, duration_min, parent_key, season, tmdb_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (row["server"], row.get("server_id"), row["session_key"], row.get("user_id"), row.get("user"), row.get("rating_key"), art, row.get("title"),
                 row.get("subtitle"), row.get("kind"), row.get("device"), row.get("player"), row.get("platform"), row.get("location"),
                 row.get("method"), row.get("resolution"), now, now, row.get("progress_pct"), row.get("duration_min"),
                 row.get("parent_key") or None, row.get("season"), row.get("tmdb_id")),
            )
            self.db.commit()
            return int(cur.lastrowid)

    def touch_play(self, play_id: int, row: dict, now: int, add_sec: int) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE plays SET last_seen = ?, watched_sec = watched_sec + ?, progress_pct = ?, method = ?, resolution = ? WHERE id = ?",
                (now, max(0, add_sec), row.get("progress_pct"), row.get("method"), row.get("resolution"), play_id),
            )
            self.db.commit()

    def stop_play(self, play_id: int) -> None:
        with self.lock:
            self.db.execute("UPDATE plays SET stopped_at = last_seen WHERE id = ? AND stopped_at IS NULL", (play_id,))
            self.db.commit()

    def close_stale_plays(self, older_than_sec: int = 300) -> None:
        with self.lock:
            self.db.execute("UPDATE plays SET stopped_at = last_seen WHERE stopped_at IS NULL AND last_seen < ?", (int(time.time()) - older_than_sec,))
            self.db.commit()

    def import_play(self, rec: dict) -> bool:
        """Insert a play from Plex's own history; returns False if it was already imported (under any name the
        server had before, so importing again after a server was renamed or re-added adds nothing twice)."""
        key = f"hist-{rec['rating_key']}-{rec['account']}"
        with self.lock:
            if rec.get("server_id") and self.db.execute(
                    "SELECT 1 FROM plays WHERE server_id = ? AND session_key = ? AND rating_key = ? AND started_at = ?",
                    (rec["server_id"], key, rec["rating_key"], rec["viewed_at"])).fetchone():
                return False
            cur = self.db.execute(
                """INSERT OR IGNORE INTO plays (server, server_id, session_key, user_id, username, rating_key, art, title, subtitle, kind,
                   started_at, last_seen, stopped_at, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'plex')""",
                (rec["server"], rec.get("server_id"), key, rec.get("user_id"), rec.get("username"), rec["rating_key"],
                 rec.get("art"), rec.get("title"), rec.get("subtitle"), rec.get("kind"), rec["viewed_at"], rec["viewed_at"], rec["viewed_at"]),
            )
            self.db.commit()
            return cur.rowcount > 0

    def art_for(self, server_id: int, rating_key: str) -> str | None:
        """The newest cover path saved for this item on this server, whatever the server was called then."""
        r = self.db.execute("SELECT art FROM plays WHERE server_id = ? AND rating_key = ? AND art IS NOT NULL ORDER BY started_at DESC LIMIT 1",
                            (int(server_id), rating_key)).fetchone()
        return r["art"] if r else None

    # ---------- local admins ----------
    def list_admins(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT id, username, created, last_login FROM local_admins ORDER BY username")]

    def get_admin(self, username: str) -> dict | None:
        r = self.db.execute("SELECT * FROM local_admins WHERE username = ?", (username,)).fetchone()
        return dict(r) if r else None

    def get_admin_by_id(self, admin_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM local_admins WHERE id = ?", (admin_id,)).fetchone()
        return dict(r) if r else None

    def add_admin(self, username: str, pw_hash: str) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO local_admins (username, pw_hash, created) VALUES (?,?,?)", (username, pw_hash, int(time.time())))
            self.db.commit()
            return int(cur.lastrowid)

    def set_admin_password(self, admin_id: int, pw_hash: str) -> None:
        with self.lock:
            self.db.execute("UPDATE local_admins SET pw_hash = ? WHERE id = ?", (pw_hash, admin_id))
            self.db.execute("DELETE FROM auth_sessions WHERE kind = 'local' AND subject = ?", (str(admin_id),))
            self.db.commit()

    def delete_admin(self, admin_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM local_admins WHERE id = ?", (admin_id,))
            self.db.execute("DELETE FROM auth_sessions WHERE kind = 'local' AND subject = ?", (str(admin_id),))
            self.db.commit()

    def mark_login(self, kind: str, subject: str) -> None:
        with self.lock:
            if kind == "local":
                self.db.execute("UPDATE local_admins SET last_login = ? WHERE id = ?", (int(time.time()), subject))
            else:
                self.db.execute("UPDATE users SET last_login = ? WHERE plex_id = ?", (int(time.time()), subject))
            self.db.commit()

    # ---------- login sessions ----------
    def add_session(self, token_hash: str, kind: str, subject: str, ttl: int) -> None:
        now = int(time.time())
        with self.lock:
            self.db.execute("DELETE FROM auth_sessions WHERE expires < ?", (now,))
            self.db.execute("INSERT INTO auth_sessions VALUES (?,?,?,?,?)", (token_hash, kind, subject, now, now + ttl))
            self.db.commit()

    def get_session(self, token_hash: str) -> dict | None:
        r = self.db.execute("SELECT * FROM auth_sessions WHERE token_hash = ? AND expires > ?", (token_hash, int(time.time()))).fetchone()
        return dict(r) if r else None

    def delete_session(self, token_hash: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
            self.db.commit()
