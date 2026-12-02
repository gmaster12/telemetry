"""Refer a friend (Glenn's plan, Dec 2 2026).

Every member gets a personal sign-up link, /r/<code>. A friend who signs up and pays through it on the sign-up page
(signup.py keeps the code on their `signups` row) becomes a referral. A referral counts once the friend has kept
their Stripe subscription for COUNT_DAYS days; a counted referral stays counted, whatever happens later.

  2 counted friends  -> the member's subscription is half price for as long as they keep it
  5 counted friends  -> free for the life of the server

Nothing here changes a price. Reaching a level adds one `referral_rewards` row (once per level), tells the admins
in the bell, and a Hermes job outside this app emails Glenn the details from the database (`reward_reports`). He
changes the Stripe subscription by hand and marks the reward Applied in Settings, Referrals.

Rules kept here:
- One referrer per friend, the first one. A friend cannot be their own referrer (same account or same email).
- Only new people count: a friend who was already a member or a Stripe customer before signing up does not.
- The member needs an active subscription when the friend signs up: Stripe (by email or Billing link), a paid
  period set by hand, or (PayPal and unlinked payers) being shared a Greystar server right now on plex.tv.
- Admins can assign a referrer by hand (a friend who signed up without the link), remove one, and count a referral
  by hand when the friend has no Stripe subscription to check.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import time
from typing import Any, Callable

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

log = logging.getLogger("telemetry.referrals")

SCHEMA = """
CREATE TABLE IF NOT EXISTS referral_codes (
  plex_id TEXT PRIMARY KEY,
  code TEXT NOT NULL UNIQUE,
  created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS referrals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  referrer TEXT NOT NULL,
  friend TEXT NOT NULL UNIQUE,
  friend_name TEXT,
  friend_email TEXT,
  source TEXT NOT NULL,
  signup_id TEXT,
  customer TEXT,
  subscription TEXT,
  started INTEGER NOT NULL,
  state TEXT NOT NULL,
  reason TEXT,
  counted_at INTEGER,
  lost_at INTEGER,
  assigned_by TEXT,
  created INTEGER NOT NULL,
  updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS referrals_referrer ON referrals (referrer, state);
CREATE TABLE IF NOT EXISTS referral_rewards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  referrer TEXT NOT NULL,
  level INTEGER NOT NULL,
  reached_at INTEGER NOT NULL,
  applied_at INTEGER,
  applied_by TEXT,
  UNIQUE (referrer, level)
);
"""

COUNT_DAYS = 60
DAY = 86400
LEVELS = {2: "Half price", 5: "Free"}
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
CODE_LEN = 6
CODE_RE = re.compile(r"^[A-Z0-9]{4,12}$")
ACTIVE = ("active", "trialing", "past_due")     # the member's own subscription: still theirs
COUNTING = ("active", "trialing")               # the friend's subscription at day 60: it counts
ENDED = ("canceled", "unpaid", "incomplete_expired")
SHARED_TTL = 1800
GRACE = 300                                     # a Stripe customer made this close to the sign-up is the sign-up's own
TICK_SECONDS = 600
ADMINS = "admins"                               # notify.ADMINS


def clean_code(code: str | None) -> str | None:
    c = (code or "").strip().upper()
    return c if CODE_RE.match(c) else None


def mask_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    name, dom = email.split("@", 1)
    return name[:3] + "\u2022\u2022\u2022@" + dom


class Referrals:
    def __init__(self, store, directory, billing=None, http: httpx.AsyncClient | None = None, client_id: Callable[[], str] | None = None):
        self.store = store
        self.db = store.db
        self.lock = store.lock
        self.directory = directory
        self.billing = billing
        self.http = http
        self.client_id = client_id
        self.notifier: Any = None   # notify.Notifier (main.py)
        self._shared: tuple[float, set[str], set[str]] | None = None
        self._shared_lock = asyncio.Lock()
        self.last_error: str | None = None
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    # ---------- codes ----------
    def code_for(self, plex_id: str) -> str:
        pid = str(plex_id)
        with self.lock:
            r = self.db.execute("SELECT code FROM referral_codes WHERE plex_id = ?", (pid,)).fetchone()
            if r:
                return r["code"]
            for _ in range(20):
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
                try:
                    self.db.execute("INSERT INTO referral_codes (plex_id, code, created) VALUES (?,?,?)", (pid, code, int(time.time())))
                    self.db.commit()
                    return code
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("Could not make a referral code")

    def owner_of(self, code: str | None) -> str | None:
        c = clean_code(code)
        if not c:
            return None
        with self.lock:
            r = self.db.execute("SELECT plex_id FROM referral_codes WHERE code = ?", (c,)).fetchone()
        return r["plex_id"] if r else None

    # ---------- who is who ----------
    def _user(self, plex_id: str) -> dict:
        return self.directory.get_user(str(plex_id)) or {}

    def _name(self, plex_id: str) -> str:
        u = self._user(plex_id)
        return u.get("title") or u.get("username") or u.get("email") or str(plex_id)

    def _emails(self, plex_id: str) -> set[str]:
        """The member's Plex email and every Billing link to them."""
        u = self._user(plex_id)
        out = {(u.get("email") or "").lower()} - {""}
        with self.lock:
            out |= {r["email"] for r in self.db.execute("SELECT email FROM billing_links WHERE plex_id = ?", (str(plex_id),))}
        return out

    def _subs(self, plex_id: str) -> list[dict]:
        """Every Stripe subscription matched to this member (by email or Billing link), newest first."""
        emails = self._emails(plex_id)
        if not emails:
            return []
        q = ",".join("?" * len(emails))
        with self.lock:
            try:
                rows = self.db.execute(
                    f"SELECT s.* FROM stripe_subscriptions s JOIN stripe_customers c ON c.id = s.customer WHERE c.email IN ({q}) "
                    "ORDER BY s.created DESC", list(emails)).fetchall()
            except sqlite3.OperationalError:   # Billing never set up: no Stripe tables
                return []
        return [dict(r) for r in rows]

    async def _shared_now(self) -> tuple[set[str], set[str]] | None:
        """Plex ids and emails of everyone shared a Greystar server right now, asked of plex.tv (kept 30 minutes)."""
        if self._shared and time.monotonic() - self._shared[0] < SHARED_TTL:
            return self._shared[1], self._shared[2]
        if self.http is None or self.client_id is None:
            return None
        async with self._shared_lock:
            if self._shared and time.monotonic() - self._shared[0] < SHARED_TTL:
                return self._shared[1], self._shared[2]
            from .plex import PlexAccount, PlexError   # here: plex.py is only needed when the app runs
            acct = PlexAccount(self.http, self.client_id())
            ids, emails, ok = set(), set(), False
            for _, tok in self.store.account_tokens():
                try:
                    for u in await acct.shared_users(tok):
                        if u.get("server_ids") or u.get("server_names"):
                            ids.add(str(u["id"]))
                            if u.get("email"):
                                emails.add(u["email"].lower())
                    ok = True
                except (PlexError, httpx.HTTPError) as e:
                    log.warning("Referrals: plex.tv user list failed for one account: %s", e)
            if not ok:
                return (self._shared[1], self._shared[2]) if self._shared else None
            self._shared = (time.monotonic(), ids, emails)
            return ids, emails

    async def active(self, plex_id: str) -> tuple[bool, str]:
        """Has this member got an active subscription now. (yes/no, how we know)."""
        pid = str(plex_id)
        u = self._user(pid)
        if not u or u.get("disabled"):
            return False, "no account"
        if any(s["status"] in ACTIVE for s in self._subs(pid)):
            return True, "stripe"
        if self.billing is not None:
            try:
                if self.billing.manual_paid(pid):
                    return True, "manual"
            except Exception:  # noqa: BLE001
                pass
        if u.get("is_owner"):
            return True, "owner"
        if u.get("source") == "emby":
            return True, "emby"
        shared = await self._shared_now()
        if shared is None:   # plex.tv cannot be asked and nothing is known: the saved server list is the best there is
            try:
                return (bool(json.loads(u.get("servers") or "[]")), "servers")
            except ValueError:
                return False, "servers"
        ids, emails = shared
        if pid in ids or (u.get("email") or "").lower() in emails:
            return True, "shared"
        return False, "not shared"

    # ---------- rows ----------
    def _row(self, rid: int) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM referrals WHERE id = ?", (int(rid),)).fetchone()
        return dict(r) if r else None

    def by_friend(self, friend: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM referrals WHERE friend = ?", (str(friend),)).fetchone()
        return dict(r) if r else None

    def of(self, referrer: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM referrals WHERE referrer = ? ORDER BY created DESC", (str(referrer),)).fetchall()
        return [dict(r) for r in rows]

    def _set(self, rid: int, **cols) -> None:
        cols["updated"] = int(time.time())
        with self.lock:
            self.db.execute(f"UPDATE referrals SET {', '.join(k + ' = ?' for k in cols)} WHERE id = ?", list(cols.values()) + [int(rid)])
            self.db.commit()

    def _insert(self, **cols) -> int:
        now = int(time.time())
        cols.setdefault("created", now)
        cols["updated"] = now
        with self.lock:
            cur = self.db.execute(f"INSERT INTO referrals ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(cols.values()))
            self.db.commit()
        return int(cur.lastrowid)

    def counted(self, referrer: str) -> int:
        with self.lock:
            return int(self.db.execute("SELECT COUNT(*) AS n FROM referrals WHERE referrer = ? AND state = 'counted'", (str(referrer),)).fetchone()["n"])

    def rewards_of(self, referrer: str) -> dict[int, dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM referral_rewards WHERE referrer = ?", (str(referrer),)).fetchall()
        return {int(r["level"]): dict(r) for r in rows}

    # ---------- new referrals from sign-ups ----------
    def _known_before(self, friend: str, email: str | None, since: int, own_customer: str | None) -> str | None:
        """Why this friend is not new, or None. `since`: when their sign-up started."""
        u = self._user(friend)
        if u and int(u.get("first_seen") or since) < since - GRACE:
            return "Already had an account before signing up"
        if email:
            with self.lock:
                try:
                    r = self.db.execute("SELECT id FROM stripe_customers WHERE lower(email) = ? AND created < ? AND id != ?",
                                        (email.lower(), since - GRACE, own_customer or "")).fetchone()
                except sqlite3.OperationalError:
                    r = None
            if r:
                return "Was already a Stripe customer before signing up"
        return None

    async def scan(self, now: int | None = None) -> int:
        """Turn paid sign-ups made through someone's link into referrals. Returns how many were added."""
        now = int(now or time.time())
        with self.lock:
            try:
                rows = [dict(r) for r in self.db.execute(
                    "SELECT s.* FROM signups s LEFT JOIN referrals f ON f.friend = s.plex_id "
                    "WHERE s.ref_code IS NOT NULL AND s.ref_code != '' AND s.state IN ('paid', 'invited', 'active') AND f.id IS NULL")]
            except sqlite3.OperationalError:   # no sign-up table (sign-up never loaded)
                return 0
        added = 0
        for s in rows:
            referrer = self.owner_of(s["ref_code"])
            if not referrer:
                continue
            friend, email = str(s["plex_id"]), (s.get("email") or "").lower() or None
            state, reason = "waiting", None
            if referrer == friend or (email and email in self._emails(referrer)):
                state, reason = "ineligible", "Used their own link"
            else:
                reason = self._known_before(friend, email, int(s["created"]), s.get("customer"))
                if reason:
                    state = "ineligible"
                else:
                    ok, _ = await self.active(referrer)
                    if not ok:
                        state, reason = "ineligible", "The referrer had no active subscription when they signed up"
            if self.by_friend(friend):   # assigned by hand meanwhile
                continue
            rid = self._insert(referrer=referrer, friend=friend, friend_name=s.get("title") or s.get("username"), friend_email=email,
                               source="link", signup_id=s["id"], customer=s.get("customer"), subscription=s.get("subscription"),
                               started=int(s.get("paid_at") or now), state=state, reason=reason)
            added += 1
            log.info("Referral %s: %s referred %s (%s)", rid, referrer, friend, state)
            if state == "waiting":
                name = s.get("title") or s.get("username") or "A friend"
                self._tell(referrer, f"referral:new:{rid}", "requests", f"{name} signed up with your link",
                           f"They count once they have kept their subscription for {COUNT_DAYS} days, on {self._day(int(s.get('paid_at') or now) + COUNT_DAYS * DAY)}.")
        return added

    # ---------- the 60 days ----------
    def _sub(self, sub_id: str | None) -> dict | None:
        if not sub_id:
            return None
        with self.lock:
            try:
                r = self.db.execute("SELECT * FROM stripe_subscriptions WHERE id = ?", (sub_id,)).fetchone()
            except sqlite3.OperationalError:
                return None
        return dict(r) if r else None

    def qualify(self, now: int | None = None) -> int:
        """Waiting referrals: count the ones whose friend kept paying 60 days, drop the ones who stopped before."""
        now = int(now or time.time())
        with self.lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM referrals WHERE state = 'waiting'")]
        changed = 0
        for r in rows:
            due = int(r["started"]) + COUNT_DAYS * DAY
            sub = self._sub(r.get("subscription"))
            if sub is None:
                continue   # Billing has not seen it yet, or no Stripe subscription (an admin counts those by hand)
            ended = sub.get("ended_at") or (sub.get("canceled_at") if sub["status"] in ENDED else None)
            if sub["status"] in ENDED or sub.get("ended_at"):
                if ended and int(ended) >= due:
                    self.count(r["id"], when=due)   # it ran past day 60 before it ended
                else:
                    self._set(r["id"], state="lost", lost_at=int(ended or now),
                              reason=f"Stopped paying on day {max(0, (int(ended or now) - int(r['started'])) // DAY)}")
                    log.info("Referral %s lost (%s)", r["id"], sub["status"])
                changed += 1
            elif now >= due and sub["status"] in COUNTING:
                self.count(r["id"], when=now)
                changed += 1
            # past_due at day 60: wait for Stripe to settle it either way
        return changed

    def count(self, rid: int, when: int | None = None, by: str | None = None) -> dict | None:
        r = self._row(rid)
        if not r or r["state"] == "counted":
            return r
        self._set(rid, state="counted", counted_at=int(when or time.time()), reason=None, lost_at=None,
                  **({"assigned_by": r.get("assigned_by") or by} if by else {}))
        name = r.get("friend_name") or "Your friend"
        self._tell(r["referrer"], f"referral:counted:{rid}", "ready", f"{name} now counts as your referral",
                   self._progress_line(r["referrer"]))
        self.reward(r["referrer"])
        return self._row(rid)

    def _progress_line(self, referrer: str) -> str:
        n = self.counted(referrer)
        if n >= 5:
            return f"{n} friends count. Your subscription is free for the life of the server."
        if n >= 2:
            return f"{n} friends count: half price is yours. {5 - n} more for free."
        return f"{n} friend counts. {2 - n} more for half price."

    # ---------- rewards ----------
    def reward(self, referrer: str, now: int | None = None) -> list[int]:
        """Add the reward rows this member has reached (once per level). Returns the levels that are new."""
        n = self.counted(referrer)
        new = []
        for level in sorted(LEVELS):
            if n < level:
                continue
            with self.lock:
                cur = self.db.execute("INSERT OR IGNORE INTO referral_rewards (referrer, level, reached_at) VALUES (?,?,?)",
                                      (str(referrer), level, int(now or time.time())))
                self.db.commit()
            if cur.rowcount:
                new.append(level)
                name = self._name(referrer)
                if self.notifier is not None:
                    try:
                        self.notifier.post(ADMINS, f"referral:reward:{referrer}:{level}", "billing",
                                           f"Referral reward: {name} reached {LEVELS[level].lower()}",
                                           f"{n} friends count. Change their Stripe subscription, then mark it applied.",
                                           "Open Referrals", "settings:referrals", urgent=True)
                    except Exception:  # noqa: BLE001
                        log.exception("Referrals: could not post the reward notice")
                log.info("Referral reward: %s reached level %s", referrer, level)
        return new

    def apply(self, reward_id: int, by: str | None, undo: bool = False) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM referral_rewards WHERE id = ?", (int(reward_id),)).fetchone()
            if not r:
                return None
            self.db.execute("UPDATE referral_rewards SET applied_at = ?, applied_by = ? WHERE id = ?",
                            (None if undo else int(time.time()), None if undo else by, int(reward_id)))
            self.db.commit()
        if self.notifier is not None:
            key = f"referral:reward:{r['referrer']}:{r['level']}"
            try:
                if undo:
                    pass
                else:
                    self.notifier.resolve(ADMINS, key, f"Referral reward applied: {self._name(r['referrer'])}",
                                          f"{LEVELS.get(int(r['level']), r['level'])} is set on their subscription.")
            except Exception:  # noqa: BLE001
                log.exception("Referrals: could not close the reward notice")
        if not undo:
            what = "half price" if int(r["level"]) == 2 else "free"
            self._tell(r["referrer"], f"referral:applied:{r['level']}", "ready", f"Your subscription is now {what}",
                       "Thanks for bringing friends to Greystar.")
        with self.lock:
            return dict(self.db.execute("SELECT * FROM referral_rewards WHERE id = ?", (int(reward_id),)).fetchone())

    # ---------- admins ----------
    def assign(self, friend: str, referrer: str, by: str | None) -> dict:
        """An admin says who referred this friend. Their Stripe subscription (if any) starts the 60 days."""
        friend, referrer = str(friend), str(referrer)
        if friend == referrer:
            raise ValueError("Someone cannot refer themselves.")
        fu, ru = self._user(friend), self._user(referrer)
        if not fu or not ru:
            raise ValueError("Both people must be in the people list.")
        if self.by_friend(friend):
            raise ValueError(f"{self._name(friend)} already has a referrer. Remove that first.")
        subs = [s for s in self._subs(friend) if s["status"] != "incomplete_expired"]
        subs.sort(key=lambda s: (s["status"] not in ACTIVE, s.get("created") or 0))
        sub = subs[0] if subs else None
        started = int(sub["created"]) if sub and sub.get("created") else int(fu.get("first_seen") or time.time())
        rid = self._insert(referrer=referrer, friend=friend, friend_name=fu.get("title") or fu.get("username"),
                           friend_email=(fu.get("email") or "").lower() or None, source="admin", customer=sub["customer"] if sub else None,
                           subscription=sub["id"] if sub else None, started=started, state="waiting",
                           reason=None if sub else "No Stripe subscription found: count it by hand", assigned_by=by)
        self.qualify()
        return self._row(rid)

    def remove(self, rid: int) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM referrals WHERE id = ?", (int(rid),)).rowcount
            self.db.commit()
        return n > 0

    def admin_view(self) -> dict:
        with self.lock:
            refs = [dict(r) for r in self.db.execute("SELECT * FROM referrals ORDER BY updated DESC LIMIT 500")]
            rewards = [dict(r) for r in self.db.execute("SELECT * FROM referral_rewards ORDER BY (applied_at IS NOT NULL), reached_at DESC")]
        people = {}
        for pid in {r["referrer"] for r in refs} | {r["friend"] for r in refs} | {r["referrer"] for r in rewards}:
            people[pid] = self._name(pid)
        counts = {}
        for r in refs:
            if r["state"] == "counted":
                counts[r["referrer"]] = counts.get(r["referrer"], 0) + 1
        out_rewards = []
        for w in rewards:
            out_rewards.append({**w, "name": people.get(w["referrer"]), "label": LEVELS.get(int(w["level"])), "counted": counts.get(w["referrer"], 0),
                                "subscriptions": [{k: s.get(k) for k in ("id", "status", "plan", "amount", "currency", "interval")}
                                                  for s in self._subs(w["referrer"]) if s["status"] in ACTIVE]})
        return {"referrals": [{**r, "referrer_name": people.get(r["referrer"]), "friend_display": r.get("friend_name") or people.get(r["friend"]),
                               "counts_on": int(r["started"]) + COUNT_DAYS * DAY} for r in refs],
                "rewards": out_rewards, "pending": sum(1 for w in rewards if not w["applied_at"]),
                "count_days": COUNT_DAYS}

    def pending(self) -> int:
        with self.lock:
            return int(self.db.execute("SELECT COUNT(*) AS n FROM referral_rewards WHERE applied_at IS NULL").fetchone()["n"])

    # ---------- the member's own page ----------
    async def me(self, plex_id: str, base_url: str, now: int | None = None) -> dict:
        now = int(now or time.time())
        pid = str(plex_id)
        ok, how = await self.active(pid)
        code = self.code_for(pid)
        friends = []
        for r in self.of(pid):
            if r["state"] == "ineligible":
                continue
            day = max(0, min(COUNT_DAYS, (now - int(r["started"])) // DAY))
            friends.append({"name": r.get("friend_name") or "A friend", "email": mask_email(r.get("friend_email")), "state": r["state"],
                            "started": r["started"], "day": day, "counts_on": int(r["started"]) + COUNT_DAYS * DAY,
                            "counted_at": r.get("counted_at"), "lost_at": r.get("lost_at"),
                            "lost_day": max(0, (int(r["lost_at"]) - int(r["started"])) // DAY) if r.get("lost_at") else None})
        order = {"waiting": 0, "counted": 1, "lost": 2}
        friends.sort(key=lambda f: (order.get(f["state"], 3), -int(f["started"])))
        rewards = self.rewards_of(pid)
        subs = [s for s in self._subs(pid) if s["status"] in ACTIVE]
        main = max(subs, key=lambda s: int(s.get("amount") or 0)) if subs else None
        return {"code": code, "link": base_url.rstrip("/") + "/r/" + code, "eligible": ok,
                "counted": sum(1 for f in friends if f["state"] == "counted"),
                "waiting": sum(1 for f in friends if f["state"] == "waiting"),
                "levels": [{"level": lv, "label": LEVELS[lv], "reached": lv in rewards, "applied": bool(rewards.get(lv, {}).get("applied_at"))}
                           for lv in sorted(LEVELS)],
                "price": {"amount": int(main["amount"] or 0), "currency": main.get("currency") or "usd", "interval": main.get("interval")} if main else None,
                "friends": friends, "count_days": COUNT_DAYS}

    # ---------- helpers ----------
    def _tell(self, plex_id: str, key: str, kind: str, title: str, body: str) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.post(f"plex:{plex_id}", key, kind, title, body, "Refer a friend", "#/refer")
        except Exception:  # noqa: BLE001  a notice is extra
            log.exception("Referrals: could not post a member notice")

    def _day(self, ts: int) -> str:
        import datetime as dt
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(self.store.get_setting("cleanup_tz") or "America/Chicago")
        except Exception:  # noqa: BLE001
            tz = dt.timezone.utc
        d = dt.datetime.fromtimestamp(ts, tz)
        return d.strftime("%b ") + str(d.day)

    async def tick(self, now: int | None = None) -> None:
        await self.scan(now)
        self.qualify(now)

    async def loop(self) -> None:
        await asyncio.sleep(45)
        while True:
            try:
                await self.tick()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("Referrals: tick failed")
            await asyncio.sleep(TICK_SECONDS)


# ---------- for the Hermes email job (read-only, nothing but the database) ----------
def reward_reports(db_path: str) -> list[dict]:
    """Every reward with what Glenn needs to change the subscription by hand. Opens the database read-only."""
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        out = []
        for w in c.execute("SELECT * FROM referral_rewards ORDER BY reached_at"):
            pid = w["referrer"]
            u = c.execute("SELECT plex_id, username, title, email, source FROM users WHERE plex_id = ?", (pid,)).fetchone()
            emails = {((u["email"] if u else "") or "").lower()} - {""}
            emails |= {r["email"] for r in c.execute("SELECT email FROM billing_links WHERE plex_id = ?", (pid,))}
            subs = []
            if emails:
                q = ",".join("?" * len(emails))
                try:
                    subs = [dict(r) for r in c.execute(
                        f"SELECT s.id, s.customer, s.status, s.plan, s.amount, s.currency, s.interval, c.email FROM stripe_subscriptions s "
                        f"JOIN stripe_customers c ON c.id = s.customer WHERE c.email IN ({q}) AND s.status IN ('active','trialing','past_due') "
                        "ORDER BY s.amount DESC", list(emails))]
                except sqlite3.OperationalError:
                    subs = []
            friends = [dict(r) for r in c.execute(
                "SELECT friend_name, friend_email, started, counted_at, source FROM referrals WHERE referrer = ? AND state = 'counted' ORDER BY counted_at",
                (pid,))]
            out.append({"id": w["id"], "level": w["level"], "label": LEVELS.get(int(w["level"])), "reached_at": w["reached_at"],
                        "applied_at": w["applied_at"], "plex_id": pid, "name": (u["title"] or u["username"]) if u else pid,
                        "username": u["username"] if u else None, "emails": sorted(emails), "source": u["source"] if u else None,
                        "subscriptions": subs, "friends": friends})
        return out
    finally:
        c.close()


class AssignIn(BaseModel):
    friend: str = Field(min_length=1, max_length=40)
    referrer: str = Field(min_length=1, max_length=40)


class ApplyIn(BaseModel):
    applied: bool = True


def make_router(svc: Referrals, me: Callable, admin: Callable, on_change: Callable | None = None) -> APIRouter:
    r = APIRouter()

    @r.get("/r/{code}")
    def go(code: str):
        """The personal link: straight to the sign-up page with the code (signup.js keeps it through the Plex sign-in)."""
        c = clean_code(code)
        if not c or not svc.owner_of(c):
            return RedirectResponse("/signup.html", status_code=302)
        return RedirectResponse(f"/signup.html?ref={c}", status_code=302)

    @r.get("/api/referrals/me")
    async def mine(request: Request):
        p = me(request)
        if not p.member:
            raise HTTPException(404, "Referrals are for members.")
        return await svc.me(p.subject, str(request.base_url))

    @r.get("/api/settings/referrals")
    def overview(request: Request):
        admin(request)
        return svc.admin_view()

    @r.post("/api/settings/referrals/assign")
    def assign(body: AssignIn, request: Request):
        p = admin(request)
        try:
            row = svc.assign(body.friend, body.referrer, p.name)
        except ValueError as e:
            raise HTTPException(422, str(e))
        if on_change:
            on_change(request, f"Set {svc._name(body.referrer)} as the referrer of {svc._name(body.friend)}")
        return {"row": row, **svc.admin_view()}

    @r.post("/api/settings/referrals/{rid}/count")
    def count_now(rid: int, request: Request):
        p = admin(request)
        row = svc._row(rid)
        if not row:
            raise HTTPException(404, "No such referral.")
        if row["state"] != "waiting":
            raise HTTPException(409, "Only a referral that is still waiting can be counted.")
        svc.count(rid, by=p.name)
        if on_change:
            on_change(request, f"Counted the referral of {row.get('friend_name') or row['friend']} by hand")
        return svc.admin_view()

    @r.delete("/api/settings/referrals/{rid}")
    def remove(rid: int, request: Request):
        admin(request)
        row = svc._row(rid)
        if not row:
            raise HTTPException(404, "No such referral.")
        svc.remove(rid)
        if on_change:
            on_change(request, f"Removed the referral of {row.get('friend_name') or row['friend']}")
        return svc.admin_view()

    @r.put("/api/settings/referrals/rewards/{wid}")
    def apply(wid: int, body: ApplyIn, request: Request):
        p = admin(request)
        if svc.apply(wid, p.name, undo=not body.applied) is None:
            raise HTTPException(404, "No such reward.")
        if on_change:
            on_change(request, "Marked a referral reward " + ("applied" if body.applied else "not applied"))
        return svc.admin_view()

    return r
