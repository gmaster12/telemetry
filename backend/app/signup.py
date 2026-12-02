"""Sign-up: a new person pays for a subscription and is added to one Plex server, with nobody doing it by hand.

Each sign-up is one row in `signups`, so a closed tab or a restart loses nothing. Its states, in order:

  plex_ok        signed in with Plex (the Plex window also makes new accounts); not a member, not already paying
  checkout_open  a Stripe Checkout was opened for them (embedded in web/signup.html)
  paid           Stripe itself says that checkout is complete and paid, and its subscription is active
  invited        the server's owner account invited them to the chosen libraries
  active         the share is live: they can sign in here and see the server in the Plex apps

Rules this file keeps:

- Payment is never taken on the browser's word. `advance` asks Stripe for the session and checks it is ours.
- One invite per paid sign-up, to the one server and the libraries chosen in Settings. Nothing here edits or
  removes a share that already exists.
- The new member's Plex token is kept (encrypted) only to accept the invite for them, then erased.
- Paid but not on the server never fails quietly: after FAIL_ALERT tries the admins are told, and it keeps trying.
- The key that opens checkouts (`signup_stripe_key`) is separate from Billing's read-only key.
- With Stripe TEST keys nothing is charged, so only the Plex accounts listed as testers can sign up; everyone else
  finds sign-up closed. Otherwise a test card would buy real access to the server.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from typing import Any, Callable

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .auth import Principal, is_admin_email, new_session, record_failure, set_cookie, throttled
from .billing import STRIPE_API, STRIPE_VERSION, StripeClient, StripeError
from .config import env
from .plex import PlexAccount, PlexError

log = logging.getLogger("telemetry.signup")

SCHEMA = """
CREATE TABLE IF NOT EXISTS signups (
  id TEXT PRIMARY KEY,
  token_hash TEXT,
  plex_id TEXT NOT NULL UNIQUE,
  username TEXT,
  title TEXT,
  email TEXT,
  thumb TEXT,
  plex_token_enc TEXT,
  state TEXT NOT NULL,
  server_id INTEGER,
  sections TEXT,
  checkout_session TEXT,
  checkout_n INTEGER NOT NULL DEFAULT 0,
  pending INTEGER NOT NULL DEFAULT 0,
  invites INTEGER NOT NULL DEFAULT 0,
  customer TEXT,
  subscription TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  alerted INTEGER NOT NULL DEFAULT 0,
  ip TEXT,
  created INTEGER NOT NULL,
  updated INTEGER NOT NULL,
  checked INTEGER NOT NULL DEFAULT 0,
  paid_at INTEGER,
  invited_at INTEGER,
  active_at INTEGER
);
CREATE INDEX IF NOT EXISTS signups_state ON signups (state, updated);
CREATE INDEX IF NOT EXISTS signups_token ON signups (token_hash);
"""

COOKIE = "gst_signup"
PIN_COOKIE = "gst_signup_pin"
COOKIE_PATH = "/api/signup/"
COOKIE_TTL = 7 * 86400
STATES = ("plex_ok", "checkout_open", "paid", "invited", "active")
IN_FLIGHT = ("checkout_open", "paid", "invited")
PLEX_LIMIT = 100           # plex.tv will not share one server with more people than this
CHECKOUT_MINUTES = 120     # how long an opened checkout stays payable
FAIL_ALERT = 3             # failed tries before the admins are told
INVITE_SETTLE = 180        # plex.tv can take a moment to list a new invite; do not call it gone before this
MAX_INVITES = 2            # invites one payment may send by itself; after that a person has to look
PENDING_ALERT = 3600       # a finished checkout whose payment Stripe has not confirmed after this long: tell the admins
CAPACITY_TTL = 120
READY_WAIT = 120           # the last screen stops waiting for the account to be made ready after this; signing in works regardless
READY_TRIES = 3600         # how long the sweep keeps trying to finish getting an account ready
PAYING = ("active", "trialing", "past_due", "unpaid")
ADMINS = "admins"          # notify.ADMINS (not imported: notify.py pulls in half the app)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def key_mode(key: str | None) -> str | None:
    """'test' or 'live', read from a Stripe key's prefix (pk_test_, sk_live_, rk_test_...)."""
    parts = (key or "").split("_")
    return parts[1] if len(parts) > 2 and parts[1] in ("test", "live") else None


class SignupStripe:
    """The few Stripe calls sign-up needs. Uses its own restricted key: Checkout Sessions write, Prices read."""

    def __init__(self, key: str, http: httpx.AsyncClient):
        self.key = key
        self.http = http

    async def _call(self, method: str, path: str, *, data: dict | None = None, params: dict | None = None, idem: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.key}", "Stripe-Version": STRIPE_VERSION}
        if idem:
            headers["Idempotency-Key"] = idem
        r = await self.http.request(method, f"{STRIPE_API}{path}", data=data, params=params, headers=headers, timeout=30.0)
        if r.status_code != 200:
            try:
                msg = r.json().get("error", {}).get("message")
            except ValueError:
                msg = None
            raise StripeError(msg or f"Stripe answered HTTP {r.status_code}")
        return r.json()

    async def create_checkout(self, signup_id: str, n: int, price: str, email: str, meta: dict, return_url: str, expires_at: int) -> dict:
        data = {"mode": "subscription", "ui_mode": "embedded", "redirect_on_completion": "if_required", "return_url": return_url,
                "line_items[0][price]": price, "line_items[0][quantity]": "1", "customer_email": email,
                "client_reference_id": signup_id, "expires_at": str(int(expires_at))}
        for k, v in meta.items():
            if v:
                data[f"metadata[{k}]"] = str(v)[:400]
                data[f"subscription_data[metadata][{k}]"] = str(v)[:400]
        return await self._call("POST", "/v1/checkout/sessions", data=data, idem=f"signup-{signup_id}-{n}")

    async def get_checkout(self, session_id: str) -> dict:
        return await self._call("GET", f"/v1/checkout/sessions/{session_id}", params={"expand[]": "subscription"})

    async def subscription(self, sub_id: str) -> dict:
        return await self._call("GET", f"/v1/subscriptions/{sub_id}")

    async def expire_checkout(self, session_id: str) -> dict:
        return await self._call("POST", f"/v1/checkout/sessions/{session_id}/expire")

    async def price(self, price_id: str) -> dict:
        try:
            return await self._call("GET", f"/v1/prices/{price_id}", params={"expand[]": "product"})
        except StripeError:   # a key without Products read still gets the price
            return await self._call("GET", f"/v1/prices/{price_id}")

    async def prices(self) -> list[dict]:
        base = {"active": "true", "type": "recurring", "limit": 100}
        try:
            page = await self._call("GET", "/v1/prices", params={**base, "expand[]": "data.product"})
        except StripeError:
            page = await self._call("GET", "/v1/prices", params=base)
        return page.get("data") or []


def plan_of(price: dict) -> dict:
    """What the sign-up page says about the plan: amount and how often. Names stay Stripe's."""
    prod = price.get("product")
    rec = price.get("recurring") or {}
    return {"id": price.get("id"), "amount": int(price.get("unit_amount") or 0), "currency": (price.get("currency") or "usd").lower(),
            "interval": rec.get("interval"), "interval_count": int(rec.get("interval_count") or 1),
            "name": (prod.get("name") if isinstance(prod, dict) else None) or price.get("nickname") or None,
            "active": bool(price.get("active")), "recurring": price.get("type") == "recurring" and bool(rec)}


class SignupClosed(Exception):
    """Sign-up cannot take this person right now. `reason`: off, setup, full or busy."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Signup:
    def __init__(self, store, directory, http: httpx.AsyncClient, client_id: Callable[[], str], billing=None):
        self.store = store
        self.db = store.db
        self.lock = store.lock
        self.directory = directory
        self.http = http
        self.client_id = client_id
        self.billing = billing
        self.notifier: Any = None   # notify.Notifier (main.py): admins hear about new and stuck sign-ups
        self.poller: Any = None     # poller.Poller (main.py): reload the people list after someone joins
        self._locks: dict[str, asyncio.Lock] = {}
        self._capacity: tuple[float, dict] | None = None
        self._cap_lock = asyncio.Lock()
        self.requests: Any = None   # seerr.Requests (main.py): the new member's Requests account is made at sign-up
        self._ready_locks: dict[str, asyncio.Lock] = {}
        self._ready_tasks: dict[str, asyncio.Task] = {}
        self._billing_lock = asyncio.Lock()
        self._billing_from = 0.0    # when the newest finished Billing refresh started
        with self.lock:
            self.db.executescript(SCHEMA)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(signups)")}
            for col in ("pending", "invites", "linked_at", "billing_at", "requests_at", "ready_at"):   # added after the first sign-up release
                if col not in cols:
                    self.db.execute(f"ALTER TABLE signups ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
            if "ref_code" not in cols:   # Refer a friend (referrals.py): whose personal link they came from
                self.db.execute("ALTER TABLE signups ADD COLUMN ref_code TEXT")
            self.db.commit()

    # ---------- settings ----------
    def settings(self) -> dict:
        g = self.store.get_setting
        try:
            sections = [str(x) for x in json.loads(g("signup_sections") or "[]")]
        except ValueError:
            sections = []
        try:
            plan = json.loads(g("signup_plan") or "null")
        except ValueError:
            plan = None
        sid = g("signup_server_id")
        cap = g("signup_cap")
        return {"enabled": g("signup_enabled") == "1", "server_id": int(sid) if sid and sid.isdigit() else None, "sections": sections,
                "price_id": g("signup_price_id"), "publishable_key": g("signup_publishable_key"), "has_key": bool(g("signup_stripe_key")),
                "mode": key_mode(g("signup_stripe_key")), "cap": max(1, min(int(cap), PLEX_LIMIT)) if cap and cap.isdigit() else PLEX_LIMIT,
                "support": g("signup_support") or "", "plan": plan,
                "testers": [x for x in (g("signup_testers") or "").lower().replace(";", ",").replace("\n", ",").replace(" ", ",").split(",") if "@" in x]}

    def is_tester(self, email: str | None, s: dict | None = None) -> bool:
        """With Stripe test keys, only these Plex accounts may sign up (nothing is charged in test mode)."""
        s = s or self.settings()
        return s["mode"] == "test" and bool(email) and email.lower() in s["testers"]

    def server(self, server_id: int | None = None) -> dict | None:
        sid = server_id if server_id is not None else self.settings()["server_id"]
        return self.store.get_server(int(sid)) if sid is not None else None

    def owner(self, server: dict | None) -> tuple[dict, str] | None:
        """(account, token) of the linked Plex account that owns this server."""
        if not server or not server.get("owner_plex_id"):
            return None
        for a, tok in self.store.account_tokens():
            if a["plex_id"] == server["owner_plex_id"]:
                return a, tok
        return None

    def problems(self, s: dict | None = None) -> list[str]:
        """What still has to be set before sign-up can be turned on. Empty when it is ready."""
        s = s or self.settings()
        out = []
        srv = self.server(s["server_id"])
        if not srv:
            out.append("Choose the server new people join.")
        elif not srv.get("enabled"):
            out.append(f"{srv['name']} is turned off.")
        elif not srv.get("machine_id") or not self.owner(srv):
            out.append(f"Link the Plex account that owns {srv['name']} (Settings, Plex servers).")
        if not s["sections"]:
            out.append("Choose at least one library to share.")
        if not s["has_key"]:
            out.append("Add the Stripe key that opens checkouts.")
        if not (s["publishable_key"] or "").startswith("pk_"):
            out.append("Add the Stripe publishable key (pk_...).")
        elif s["has_key"] and key_mode(s["publishable_key"]) != s["mode"]:
            out.append("The two Stripe keys are not from the same mode (one is test, one is live).")
        if not s["price_id"] or not s["plan"]:
            out.append("Choose the subscription price.")
        return out

    def stripe(self) -> SignupStripe:
        key = self.store.get_setting("signup_stripe_key")
        if not key:
            raise StripeError("No Stripe key is saved for sign-up.")
        return SignupStripe(key, self.http)

    def plex(self) -> PlexAccount:
        return PlexAccount(self.http, self.client_id())

    # ---------- rows ----------
    def get(self, sid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM signups WHERE id = ?", (sid,)).fetchone()
        return dict(r) if r else None

    def by_cookie(self, token: str | None) -> dict | None:
        if not token:
            return None
        with self.lock:
            r = self.db.execute("SELECT * FROM signups WHERE token_hash = ?", (_hash(token),)).fetchone()
        if not r or time.time() - max(int(r["updated"] or 0), int(r["active_at"] or 0)) > COOKIE_TTL:
            return None   # the browser's cookie runs out after a week; so does this
        return dict(r)

    def by_plex(self, plex_id: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM signups WHERE plex_id = ?", (str(plex_id),)).fetchone()
        return dict(r) if r else None

    def _set(self, sid: str, touch: bool = True, **cols) -> None:
        """touch=False: bookkeeping (when it was last looked at), which must not make the row look newly changed."""
        if touch:
            cols["updated"] = int(time.time())
        with self.lock:
            self.db.execute(f"UPDATE signups SET {', '.join(k + ' = ?' for k in cols)} WHERE id = ?", list(cols.values()) + [sid])
            self.db.commit()

    def delete(self, sid: str) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM signups WHERE id = ?", (sid,)).rowcount
            self.db.commit()
        return n > 0

    def rows(self, limit: int = 50) -> list[dict]:
        with self.lock:
            rs = self.db.execute("SELECT * FROM signups ORDER BY updated DESC LIMIT ?", (int(limit),)).fetchall()
        return [self.admin_row(dict(r)) for r in rs]

    def in_flight(self) -> int:
        with self.lock:
            return self.db.execute(f"SELECT COUNT(*) AS n FROM signups WHERE state IN ({','.join('?' * len(IN_FLIGHT))})", IN_FLIGHT).fetchone()["n"]

    def counts(self) -> dict:
        with self.lock:
            rs = self.db.execute("SELECT state, COUNT(*) AS n FROM signups GROUP BY state").fetchall()
            stuck = self.db.execute("SELECT COUNT(*) AS n FROM signups WHERE state IN ('checkout_open', 'paid', 'invited') AND alerted = 1").fetchone()["n"]
        return {**{s: 0 for s in STATES}, **{r["state"]: r["n"] for r in rs}, "stuck": stuck}

    def admin_row(self, r: dict) -> dict:
        """One sign-up for the Settings list. Never the Plex token or the cookie."""
        srv = self.store.get_server(r["server_id"]) if r.get("server_id") is not None else None
        return {"id": r["id"], "plex_id": r["plex_id"], "name": r.get("title") or r.get("username"), "username": r.get("username"),
                "email": r.get("email"), "state": r["state"], "server": srv["name"] if srv else None, "customer": r.get("customer"),
                "subscription": r.get("subscription"), "attempts": r["attempts"], "last_error": r.get("last_error"),
                "stuck": bool(r["alerted"]) and r["state"] in IN_FLIGHT, "unconfirmed": bool(r["pending"]) and r["state"] == "checkout_open",
                "created": r["created"], "updated": r["updated"],
                "paid_at": r.get("paid_at"), "active_at": r.get("active_at")}

    # ---------- room on the server ----------
    async def capacity(self, fresh: bool = False) -> dict:
        """How many people the sign-up server has against the cap: accepted shares, invites still waiting, and
        sign-ups that have paid, or have a payment form open, but are not invited yet. Asked of plex.tv, kept for two
        minutes (one caller asks at a time; the rest use its answer)."""
        s = self.settings()

        def cached() -> dict | None:
            c = self._capacity
            return c[1] if c and time.monotonic() - c[0] < CAPACITY_TTL and c[1].get("server_id") == s["server_id"] else None

        live = None if fresh else cached()
        if live is None:
            srv = self.server(s["server_id"])
            own = self.owner(srv)
            if not srv or not own:
                return {"server_id": s["server_id"], "shares": None, "invites": None, "used": None, "cap": s["cap"], "full": False,
                        "error": "The sign-up server is not set up."}
            async with self._cap_lock:
                live = None if fresh else cached()
                if live is None:
                    try:
                        acct = self.plex()
                        shares, invites = await asyncio.gather(acct.shares(own[1], srv["machine_id"]), acct.sent_invites(own[1]))
                        live = {"server_id": s["server_id"], "shares": len(shares), "invites": len(invites), "error": None}
                    except (PlexError, httpx.HTTPError) as e:
                        live = {"server_id": s["server_id"], "shares": None, "invites": None, "error": str(e) or type(e).__name__}
                    self._capacity = (time.monotonic() - (CAPACITY_TTL - 20 if live["error"] else 0), live)   # an error is kept 20 s
        with self.lock:
            held = self.db.execute("SELECT COUNT(*) AS n FROM signups WHERE server_id = ? AND state IN ('paid', 'checkout_open')",
                                   (s["server_id"],)).fetchone()["n"]
        used = None if live["shares"] is None else live["shares"] + live["invites"] + held
        return {**live, "held": held, "used": used, "cap": s["cap"], "full": used is not None and used >= s["cap"]}

    async def availability(self, email: str | None = None) -> str | None:
        """None when a new person can sign up now; otherwise why not: off, setup, test (Stripe test keys, and this
        is not a tester), full or busy (plex.tv did not answer)."""
        s = self.settings()
        if not s["enabled"]:
            return "off"
        if self.problems(s):
            return "setup"
        if s["mode"] != "live" and not self.is_tester(email, s):
            return "test"
        cap = await self.capacity()
        if cap["error"]:
            return "busy"
        return "full" if cap["full"] else None

    # ---------- step 1: who is this ----------
    async def live_member(self, plex_id: str, email: str | None) -> bool:
        """Is this Plex account shared a library on any Greystar server right now. Asked of plex.tv for every linked
        owner account, because the saved people list keeps people who left."""
        acct = self.plex()
        lists = await asyncio.gather(*[acct.shared_users(tok) for _, tok in self.store.account_tokens()])
        for users in lists:
            for u in users:
                if (u["id"] == str(plex_id) or (email and u.get("email") == email.lower())) and (u.get("server_ids") or u.get("server_names")):
                    return True
        return False

    def paying(self, plex_id: str, email: str) -> bool:
        """Does Stripe already have a running subscription under this person's email (or one linked to them by hand).
        Read from Billing's copy of Stripe, which is up to 15 minutes old."""
        if self.billing is None:
            return False
        emails = {email.lower()}
        with self.lock:
            emails |= {r["email"] for r in self.db.execute("SELECT email FROM billing_links WHERE plex_id = ?", (str(plex_id),))}
            q = ",".join("?" * len(emails))
            n = self.db.execute(
                f"SELECT COUNT(*) AS n FROM stripe_subscriptions s JOIN stripe_customers c ON c.id = s.customer "
                f"WHERE c.email IN ({q}) AND s.status IN ({','.join('?' * len(PAYING))})", list(emails) + list(PAYING)).fetchone()["n"]
        return n > 0

    async def begin(self, info: dict, token: str, ip: str | None, ref: str | None = None) -> tuple[str, str | None]:
        """Someone finished the Plex sign-in on the sign-up page. Returns (outcome, cookie token).

        Outcomes: `go` (a sign-up was started or picked up again; the cookie is theirs), `member` (already on a
        server: sign in instead), `paying` (already has a subscription), `disabled`, `noemail`, or a closed
        reason (off, setup, test, full, busy).
        ref: the referral code from a member's personal link (/r/<code>), kept on the row; the first one sticks."""
        pid, email = str(info["id"]), (info.get("email") or "").lower() or None
        if not email:
            return "noemail", None
        if is_admin_email(email):
            return "member", None
        user = self.directory.get_user(pid)
        if user and user.get("disabled"):
            return "disabled", None
        cookie = secrets.token_urlsafe(32)
        mine = {"token_hash": _hash(cookie), "plex_token_enc": self.store.box.seal(token), "ip": ip}
        who = {"username": info.get("username"), "title": info.get("title"), "email": email, "thumb": info.get("thumb")}
        async with self._lock_for("plex:" + pid):   # one at a time per Plex account (two tabs, a double click)
            row = self.by_plex(pid)
            if row and row["state"] in IN_FLIGHT:
                # They came back (closed the tab after paying, say): carry on where it stood. The email the payment
                # and the invite were made for stays as it is, whatever their Plex account says now.
                self._set(row["id"], **mine, **({"ref_code": ref} if ref and not row.get("ref_code") else {}))
                return "go", cookie
            try:
                member = await self.live_member(pid, email)
            except (PlexError, httpx.HTTPError):
                return "busy", None
            if member:
                return "member", None
            if self.paying(pid, email):
                return "paying", None
            if row and row.get("subscription"):
                # They joined through here before and are off the server now. Billing's copy of Stripe can be minutes
                # old (or not connected), so ask Stripe itself before letting them pay a second time.
                try:
                    sub = await self.stripe().subscription(row["subscription"])
                except (StripeError, httpx.HTTPError):
                    return "busy", None
                if sub.get("status") in PAYING:
                    return "paying", None
            why = await self.availability(email)
            if why:
                return ("off" if why == "test" else why), None
            now = int(time.time())
            if row:   # an earlier sign-up that never paid, or a member who left and is coming back
                async with self._lock_for(row["id"]):
                    cur = self.get(row["id"])
                    keep_ref = {"ref_code": ref} if ref and not (cur or {}).get("ref_code") else {}
                    if cur and cur["state"] in IN_FLIGHT:   # another tab opened a payment form meanwhile: leave it be
                        self._set(row["id"], **mine, **keep_ref)
                    else:
                        self._set(row["id"], **mine, **who, **keep_ref, state="plex_ok", server_id=None, sections=None, checkout_session=None,
                                  customer=None, subscription=None, attempts=0, last_error=None, alerted=0, created=now, checked=0,
                                  paid_at=None, invited_at=None, active_at=None, pending=0, invites=0)
            else:
                with self.lock:
                    self.db.execute(
                        "INSERT INTO signups (id, token_hash, plex_id, username, title, email, thumb, plex_token_enc, state, ip, created, updated, ref_code) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (secrets.token_urlsafe(12), mine["token_hash"], pid, who["username"], who["title"], email, who["thumb"],
                         mine["plex_token_enc"], "plex_ok", ip, now, now, ref))
                    self.db.commit()
        return "go", cookie

    # ---------- step 2: pay ----------
    async def checkout(self, row: dict, base_url: str) -> dict:
        """The Stripe Checkout for this sign-up: the one already open, or a new one. Returns {client_secret} or {paid: True}."""
        async with self._lock_for(row["id"]):
            row = self.get(row["id"])   # as it is now, not as the caller read it
            if not row:
                raise SignupClosed("off")
            if row["state"] not in ("plex_ok", "checkout_open"):
                return {"paid": True}
            s = self.settings()
            api = self.stripe()
            if row["state"] == "checkout_open" and row.get("checkout_session"):
                sess = await api.get_checkout(row["checkout_session"])
                if sess.get("status") == "open" and sess.get("client_secret"):
                    return {"client_secret": sess["client_secret"]}
                if sess.get("status") == "complete":
                    return {"paid": True}
            why = await self.availability(row["email"])
            if why and not (why == "full" and row["state"] == "checkout_open"):   # their own open form is what holds the last place
                raise SignupClosed("off" if why == "test" else why)
            # Counted before Stripe is asked: if the answer is lost, the next try uses a new idempotency key instead of
            # tripping over the old one (the times in the request differ). A checkout nobody was shown just expires.
            n = int(row["checkout_n"] or 0) + 1
            self._set(row["id"], checkout_n=n)
            meta = {"signup_id": row["id"], "plex_id": row["plex_id"], "plex_username": row.get("username")}
            sess = await api.create_checkout(row["id"], n, s["price_id"], row["email"], meta, base_url.rstrip("/") + "/signup.html",
                                             int(time.time()) + CHECKOUT_MINUTES * 60)
            if not sess.get("client_secret"):
                raise StripeError("Stripe did not return a checkout to show.")
            self._set(row["id"], state="checkout_open", checkout_session=sess["id"], server_id=s["server_id"],
                      sections=json.dumps(s["sections"]), last_error=None, pending=0)
            return {"client_secret": sess["client_secret"]}

    # ---------- steps 3 and 4: paid, invited, on the server ----------
    def _lock_for(self, sid: str) -> asyncio.Lock:
        return self._locks.setdefault(sid, asyncio.Lock())

    async def advance(self, sid: str, min_gap: float = 0) -> dict | None:
        """Move one sign-up as far forward as it can go right now. Safe to call as often as you like: one runs at a
        time per sign-up, and every step first looks at what is already true at Stripe and plex.tv.
        min_gap: do nothing if it was looked at less than this many seconds ago (the page asks every few seconds)."""
        async with self._lock_for(sid):
            row = self.get(sid)
            if not row or row["state"] not in IN_FLIGHT:
                return row
            if min_gap and time.time() - int(row["checked"] or 0) < min_gap:
                return row
            self._set(sid, touch=False, checked=int(time.time()))
            try:
                if row["state"] == "checkout_open":
                    row = await self._payment(row)
                if row["state"] == "paid":
                    row = await self._invite(row)
                if row["state"] == "invited":
                    row = await self._accept(row)
            except (PlexError, StripeError, httpx.HTTPError) as e:
                self._failed(self.get(sid), e)
            except Exception as e:  # noqa: BLE001  anything else is a fault here, but it must still be counted and reported
                log.exception("Sign-up %s: unexpected error", sid)
                self._failed(self.get(sid), e)
            return self.get(sid)

    async def _payment(self, row: dict) -> dict:
        if not row.get("checkout_session"):
            self._set(row["id"], state="plex_ok")
            return self.get(row["id"])
        sess = await self.stripe().get_checkout(row["checkout_session"])
        if row["attempts"]:   # Stripe is answering again
            self._set(row["id"], touch=False, attempts=0, last_error=None)
            self._resolve_notice("signup:stripe", "Stripe is answering again", "Sign-up can check payments again.")
        sub = sess.get("subscription")
        real = sess.get("livemode") is True or self.is_tester(row["email"])   # a test-mode payment is no payment
        if sess.get("status") == "expired":
            self._set(row["id"], state="plex_ok", checkout_session=None, pending=0)
        elif (real and sess.get("status") == "complete" and sess.get("payment_status") == "paid" and sess.get("mode") == "subscription"
              and sess.get("client_reference_id") == row["id"] and isinstance(sub, dict) and sub.get("status") == "active"):
            cust = sess.get("customer")
            self._set(row["id"], state="paid", paid_at=int(time.time()), subscription=sub.get("id"), pending=0,
                      customer=cust if isinstance(cust, str) else (cust or {}).get("id"), attempts=0, last_error=None)
            self._capacity = None
            log.info("Sign-up %s (%s) paid: %s", row["id"], row.get("username"), sub.get("id"))
        elif sess.get("status") == "complete" and not row["pending"]:
            # The form was finished but the money is not confirmed (a slow payment method, or a session that is not
            # ours to honour). Nothing is granted; remember since when, so the admins hear if it stays this way.
            self._set(row["id"], pending=int(time.time()))
        elif sess.get("status") == "open" and row["pending"]:
            self._set(row["id"], pending=0)
        return self.get(row["id"])

    async def _share_state(self, tok: str, machine_id: str, row: dict) -> tuple[str, dict | None]:
        """Where this person stands on the server: ('accepted', share), ('pending', invite) or ('none', None)."""
        acct = self.plex()
        for sh in await acct.shares(tok, machine_id):
            if sh["user_id"] == row["plex_id"] or (sh.get("email") and sh["email"] == row["email"]):
                return ("accepted" if sh["accepted"] else "pending"), sh
        for inv in await acct.sent_invites(tok):
            if inv.get("email") and inv["email"] == row["email"]:
                return "pending", inv
        return "none", None

    def _target(self, row: dict) -> tuple[dict, dict, str]:
        srv = self.server(row["server_id"])
        own = self.owner(srv)
        if not srv or not srv.get("machine_id") or not own:
            raise PlexError("The sign-up server has no linked owner account any more.")
        return srv, own[0], own[1]

    async def _invite(self, row: dict) -> dict:
        srv, _, tok = self._target(row)
        where, _ = await self._share_state(tok, srv["machine_id"], row)
        if where == "accepted":
            return self._finish(row, srv)
        if where == "none":
            if int(row["invites"] or 0) >= MAX_INVITES:
                raise PlexError(f"The Plex invite was sent {MAX_INVITES} times and is gone again. Not sending another: "
                                "check with this person, then press Try again now.")
            await self.plex().invite(tok, srv["machine_id"], row["email"], json.loads(row.get("sections") or "[]"))
            self._set(row["id"], invites=int(row["invites"] or 0) + 1)
            self._capacity = None
            log.info("Sign-up %s (%s) invited to %s", row["id"], row.get("username"), srv["name"])
        self._set(row["id"], state="invited", invited_at=int(time.time()), attempts=0, last_error=None)
        return self.get(row["id"])

    async def _accept(self, row: dict) -> dict:
        srv, owner, tok = self._target(row)
        where, _ = await self._share_state(tok, srv["machine_id"], row)
        if where == "accepted":
            return self._finish(row, srv)
        acct = self.plex()
        user_token = self.store.box.open(row.get("plex_token_enc"))
        if user_token:
            try:
                waiting = await acct.received_invites(user_token)
            except PlexError as e:
                if getattr(e, "status", None) in (401, 403):   # their sign-in ran out: stop asking with it
                    self._set(row["id"], plex_token_enc=None)
                raise
            # Only an invite from the owner of the sign-up server is accepted on their behalf, never anybody else's.
            names = {str(owner.get(k) or "").lower() for k in ("username", "email")} - {""}
            mine = [i for i in waiting if i["server"] == "1" and ({str(i.get("username") or "").lower(), i.get("email") or ""} & names)]
            if mine:
                await acct.accept_invite(user_token, mine[0])
                where, _ = await self._share_state(tok, srv["machine_id"], row)
                return self._finish(row, srv) if where == "accepted" else row
        if where == "none" and int(time.time()) - int(row["invited_at"] or 0) > INVITE_SETTLE:
            # No invite on either side any more (declined, or removed by hand): send it again on the next pass.
            self._set(row["id"], state="paid")
            raise PlexError("The Plex invite was no longer there. Sending it again.")
        return row   # still waiting: they can also accept it themselves (Plex emailed them); the sweep notices

    def _finish(self, row: dict, srv: dict) -> dict:
        """The share is live. Put them in the people list so Sign in with Plex works at once, forget their token."""
        self.directory.upsert_user({"id": row["plex_id"], "username": row.get("username"), "title": row.get("title"),
                                    "email": row.get("email"), "thumb": row.get("thumb")}, shared=True)
        user = self.directory.get_user(row["plex_id"]) or {}
        if user.get("servers") is None:
            self.directory.upsert_user({"id": row["plex_id"], "servers": [srv["name"]]})
        else:
            self.directory.add_user_server(row["plex_id"], srv["name"])
        was_stuck = bool(row["alerted"])
        self._set(row["id"], state="active", active_at=int(time.time()), plex_token_enc=None, attempts=0, last_error=None, alerted=0)
        self._capacity = None
        log.info("Sign-up %s (%s) is on %s", row["id"], row.get("username"), srv["name"])
        try:
            self._link(self.get(row["id"]))
        except Exception:  # noqa: BLE001  prepare() tries again; the member is already in
            log.exception("Sign-up %s: could not match the subscription in Billing", row["id"])
        name = row.get("title") or row.get("username") or row.get("email")
        if was_stuck:
            self._resolve_notice(f"signup:stuck:{row['id']}", f"{name} is on {srv['name']} now", "The sign-up finished.")
        if self.notifier is not None:
            try:
                self.notifier.post(ADMINS, f"signup:new:{row['id']}", "billing", f"New sign-up: {name}",
                                   f"Paid and added to {srv['name']}.", "Open Sign-up", "settings:signup")
            except Exception:  # noqa: BLE001  a notice is extra; the member is already in
                log.exception("Sign-up: could not post the new-member notice")
        if self.poller is not None:
            self.poller.users_synced_at = 0   # read the people list from plex.tv again
            self.poller.kick()
        return self.get(row["id"])

    # ---------- after they are in: Billing match, Billing refresh, Requests account ----------
    def _link(self, row: dict) -> None:
        """Match the subscription to the Plex account in Billing for good. The checkout email is their Plex email
        today; the link keeps the match if they change their Plex email later. A link somebody made by hand to a
        different person is left alone."""
        if row["linked_at"]:
            return
        email = (row.get("email") or "").strip().lower()
        if self.billing is not None and email:
            have = self.db.execute("SELECT plex_id FROM billing_links WHERE email = ?", (email,)).fetchone()
            if have is None:
                self.billing.link(email, row["plex_id"])
            elif str(have["plex_id"]) != str(row["plex_id"]):
                log.warning("Sign-up %s: %s is already linked by hand to another person in Billing; left as it is", row["id"], email)
        self._set(row["id"], touch=False, linked_at=int(time.time()))

    async def _refresh_billing(self, row: dict) -> None:
        """Put the new subscription into Billing, so the dashboard shows it. Only this customer is read from Stripe,
        which takes a second or two; reading the whole account takes minutes. If that cannot be done (the Billing
        key cannot read this customer), the whole account is read instead: one such refresh at a time, and one that
        started after this person was added serves everybody waiting."""
        key = self.store.get_setting("stripe_key")
        if self.billing is None or not key:
            return   # Billing is not set up: nothing to refresh
        if row.get("customer"):
            try:
                snap = await StripeClient(key, self.http).one_customer(row["customer"])
                if any(s.get("id") == row.get("subscription") for s in snap["subscriptions"]):
                    self.billing.save_customer(snap)
                    return
                log.warning("Sign-up %s: the Billing key does not see the new subscription yet; reading the whole account", row["id"])
            except (StripeError, httpx.HTTPError) as e:
                log.warning("Sign-up %s: could not read the one customer for Billing (%s); reading the whole account", row["id"], e)
        if self.poller is None:
            return
        async with self._billing_lock:
            if self._billing_from >= int(row["active_at"] or 0):
                return
            started = time.time()
            await self.poller.sync_billing()
            self._billing_from = started

    async def _requests_account(self, row: dict) -> None:
        if self.requests is None or not self.requests.configured():
            return
        who = Principal(kind="plex", subject=str(row["plex_id"]), name=row.get("title") or row.get("username") or "", role="viewer",
                        email=row.get("email"))
        await self.requests.seerr_user(who, self.directory)

    async def prepare(self, sid: str) -> dict | None:
        """Get a finished sign-up's dashboard account ready. Each part is done once and remembered; a part that
        fails is tried again by the sweep. None of it is needed to sign in, so the page stops waiting after
        READY_WAIT."""
        async with self._ready_locks.setdefault(sid, asyncio.Lock()):
            row = self.get(sid)
            if not row or row["state"] != "active" or row["ready_at"]:
                return row
            failed = None
            for col, step in (("linked_at", None), ("billing_at", self._refresh_billing), ("requests_at", self._requests_account)):
                if row[col]:
                    continue
                try:
                    if step is None:
                        self._link(row)
                    else:
                        await step(row)
                        self._set(sid, touch=False, **{col: int(time.time())})
                except Exception as e:  # noqa: BLE001  the other parts still run; the sweep comes back for this one
                    failed = f"{col[:-3]}: {e}"
                    log.warning("Sign-up %s: getting the account ready, %s", sid, failed)
            row = self.get(sid)
            if all(row[c] for c in ("linked_at", "billing_at", "requests_at")):
                self._set(sid, touch=False, ready_at=int(time.time()), last_error=None)
            elif failed:
                self._set(sid, touch=False, last_error=("Account not fully ready: " + failed)[:300])
            return self.get(sid)

    def prepare_soon(self, sid: str) -> None:
        """Start prepare() in the background unless it is already running (the status route calls this)."""
        t = self._ready_tasks.get(sid)
        if t is None or t.done():
            self._ready_tasks[sid] = asyncio.get_running_loop().create_task(self.prepare(sid))

    def ready(self, row: dict) -> dict:
        """What the last screen's progress bar shows."""
        waited = int(time.time()) - int(row["active_at"] or 0) > READY_WAIT
        return {"matched": bool(row["linked_at"]), "billing": bool(row["billing_at"]), "requests": bool(row["requests_at"]),
                "done": bool(row["ready_at"]) or waited, "late": waited and not row["ready_at"]}

    def _resolve_notice(self, key: str, title: str, body: str) -> None:
        if self.notifier is not None:
            try:
                self.notifier.resolve(ADMINS, key, title, body)
            except Exception:  # noqa: BLE001
                log.exception("Sign-up: could not close a notice")

    def _failed(self, row: dict | None, e: Exception) -> None:
        if not row:
            return
        msg = (str(e) or type(e).__name__)[:300]
        n = int(row["attempts"] or 0) + 1
        self._set(row["id"], attempts=n, last_error=msg)
        log.warning("Sign-up %s (%s) could not move on from %s (try %d): %s", row["id"], row.get("username"), row["state"], n, msg)
        if row["state"] == "checkout_open":
            # Stripe could not be asked whether they paid. They may not have; but if this keeps up nobody who pays
            # gets in, so the admins hear about it once (one notice for all, not one per person).
            if n >= FAIL_ALERT and self.notifier is not None:
                try:
                    self.notifier.post(ADMINS, "signup:stripe", "billing", "Sign-up cannot check payments with Stripe",
                                       f"Nobody who pays can be added until this works: {msg}", "Open Sign-up", "settings:signup", urgent=True)
                except Exception:  # noqa: BLE001
                    log.exception("Sign-up: could not post the Stripe notice")
        elif n >= FAIL_ALERT and not row["alerted"]:
            self._alert(row, f"They paid but could not be added to Plex: {msg}")

    def _alert(self, row: dict, body: str, title: str = "Paid sign-up needs you") -> None:
        """Tell the admins once about this sign-up. If the notice cannot be posted it is tried again next time."""
        name = row.get("title") or row.get("username") or row.get("email")
        if self.notifier is not None:
            try:
                self.notifier.post(ADMINS, f"signup:stuck:{row['id']}", "billing", f"{title}: {name}", body,
                                   "Open Sign-up", "settings:signup", urgent=True)
            except Exception:  # noqa: BLE001
                log.exception("Sign-up: could not post the stuck notice")
                return
        self._set(row["id"], touch=False, alerted=1)

    # ---------- keeping unfinished sign-ups moving ----------
    @staticmethod
    def due(row: dict, now: int) -> bool:
        """Is it time for the sweep to look at this sign-up again."""
        since = now - int(row["checked"] or 0)
        if row["state"] == "checkout_open":
            return since >= 60
        if row["state"] == "paid":
            return since >= (60 if int(row["attempts"] or 0) < FAIL_ALERT else 3600)
        if row["state"] == "invited":
            return since >= (60 if now - int(row["invited_at"] or 0) < 3600 else 900)
        return False

    async def sweep(self, now: int | None = None) -> int:
        """Finish what people left half done (paid, then closed the tab), and tidy up what never got paid for."""
        now = int(now or time.time())
        with self.lock:
            self.db.execute("DELETE FROM signups WHERE state = 'plex_ok' AND updated < ?", (now - 86400,))
            # Nobody's Plex sign-in is kept for more than a week after they started, used or not.
            self.db.execute("UPDATE signups SET plex_token_enc = NULL WHERE plex_token_enc IS NOT NULL AND created < ?", (now - 7 * 86400,))
            self.db.commit()
            ids = [r["id"] for r in self.db.execute(f"SELECT id FROM signups WHERE state IN ({','.join('?' * len(IN_FLIGHT))})", IN_FLIGHT)]
        moved = 0
        for sid in ids:
            try:   # one sign-up going wrong must not stop the others being looked at
                r = self.get(sid)
                if not r or r["state"] not in IN_FLIGHT:
                    continue
                if not r["alerted"]:
                    if r["state"] == "invited" and now - int(r["invited_at"] or now) > 86400:
                        self._alert(r, "They paid a day ago and still have not accepted the Plex invite.")
                    elif r["state"] == "checkout_open" and r["pending"] and now - int(r["pending"]) > PENDING_ALERT:
                        self._alert(r, "They finished the payment form over an hour ago, but Stripe has not confirmed the payment. "
                                       "They are not on Plex. Look at this checkout in Stripe.", "Sign-up payment not confirmed")
                if not self.due(r, now):
                    continue
                after = await self.advance(sid)
                moved += int(bool(after) and after["state"] != r["state"])
            except Exception:  # noqa: BLE001
                log.exception("Sign-up sweep: %s failed", sid)
        with self.lock:
            unready = [r["id"] for r in self.db.execute("SELECT id FROM signups WHERE state = 'active' AND ready_at = 0 AND active_at > ?", (now - READY_TRIES,))]
        for sid in unready:
            try:
                await self.prepare(sid)
            except Exception:  # noqa: BLE001
                log.exception("Sign-up sweep: getting %s ready failed", sid)
        for key in [k for k, t in self._ready_tasks.items() if t.done()]:
            self._ready_tasks.pop(key, None)
            self._ready_locks.pop(key, None)
        for key in [k for k, lk in self._locks.items() if not lk.locked() and (self.get(k) or {}).get("state") not in IN_FLIGHT]:
            self._locks.pop(key, None)
        return moved

    async def loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001  the next pass tries again
                log.exception("Sign-up sweep failed")

    # ---------- what the sign-up page is told ----------
    def view(self, row: dict | None) -> dict:
        if not row:
            return {"step": "plex"}
        srv = self.server(row["server_id"]) if row.get("server_id") is not None else self.server()
        out = {"name": row.get("title") or row.get("username"), "email": row.get("email"), "server": srv["name"] if srv else None}
        st = row["state"]
        if st == "checkout_open" and row["pending"]:   # the form is finished; Stripe has not confirmed the money yet
            return {**out, "step": "working", "confirming": True, "stuck": bool(row["alerted"]), "accept": False}
        if st in ("plex_ok", "checkout_open"):
            return {**out, "step": "pay"}
        if st == "active":
            return {**out, "step": "done", "ready": self.ready(row)}
        waiting = st == "invited" and not row.get("plex_token_enc")
        return {**out, "step": "working", "confirming": False, "stuck": bool(row["alerted"]) or int(row["attempts"] or 0) >= FAIL_ALERT,
                "accept": waiting or (st == "invited" and int(time.time()) - int(row["invited_at"] or 0) > 45)}


# ---------- routes ----------
class SettingsIn(BaseModel):
    enabled: bool | None = None
    server_id: int | None = None
    sections: list[str] | None = Field(default=None, max_length=100)
    price_id: str | None = Field(default=None, max_length=120)
    publishable_key: str | None = Field(default=None, max_length=300)
    stripe_key: str | None = Field(default=None, max_length=300)
    cap: int | None = Field(default=None, ge=1, le=PLEX_LIMIT)
    support: str | None = Field(default=None, max_length=300)
    testers: str | None = Field(default=None, max_length=2000)


CLOSED_WORDS = {
    "off": "Sign-ups are closed right now.",
    "setup": "Sign-ups are closed right now.",
    "test": "Sign-ups are closed right now.",
    "full": "We are full right now. Please check back soon.",
    "busy": "We could not reach Plex just now. Please try again in a minute.",
}


def make_router(svc: Signup, admin: Callable[[Request], Any], client_ip: Callable[[Request], str],
                on_member: Callable[[Request, dict, str], None] | None = None,
                on_change: Callable[[Request, str], None] | None = None) -> APIRouter:
    r = APIRouter()
    pins: dict[str, tuple[int, float]] = {}

    def secure(request: Request) -> bool:
        return request.url.scheme == "https" or env("COOKIE_SECURE", "auto") == "true"

    PLEX_DOWN = "We could not reach Plex just now. Please try again in a minute."

    def mine(request: Request) -> dict:
        row = svc.by_cookie(request.cookies.get(COOKIE))
        if not row:
            raise HTTPException(401, "Start the sign-up again.")
        return row

    # ----- public: the sign-up page -----
    @r.get("/api/signup/config")
    async def config():
        s = svc.settings()
        why = await svc.availability()
        srv = svc.server(s["server_id"])
        ready = s["enabled"] and not svc.problems(s)
        return {"open": why is None, "reason": "off" if why == "test" else why, "message": CLOSED_WORDS.get(why or ""),
                # Stripe test keys: closed to the public; the listed test accounts get in from /signup.html?test
                "test": ready and s["mode"] == "test",
                # Someone who paid and lost their place can always come back, even while sign-up is closed.
                "resume": svc.in_flight() > 0,
                "plan": s["plan"] if ready else None, "publishable_key": s["publishable_key"] if ready else None,
                "server": srv["name"] if srv and s["enabled"] else None, "support": s["support"]}

    @r.post("/api/signup/plex/start")
    async def plex_start(request: Request):
        ip = client_ip(request)
        if throttled("signup:" + ip, limit=20, window=600):
            raise HTTPException(429, "Too many attempts. Wait a few minutes.")
        record_failure("signup:" + ip)   # every start counts, so one address gets 20 per 10 minutes
        if not svc.settings()["enabled"] and not svc.in_flight():
            raise HTTPException(403, CLOSED_WORDS["off"])
        try:
            pin = await svc.plex().create_pin()
        except (PlexError, httpx.HTTPError):
            raise HTTPException(502, PLEX_DOWN)
        now = time.time()
        for k, (_, t) in list(pins.items()):
            if now - t > 900:
                pins.pop(k, None)
        nonce = uuid.uuid4().hex
        pins[nonce] = (int(pin["pin_id"]), now)
        resp = JSONResponse(pin)
        resp.set_cookie(PIN_COOKIE, nonce, max_age=900, httponly=True, samesite="lax", path=COOKIE_PATH, secure=secure(request))
        return resp

    @r.get("/api/signup/plex/check/{pin_id}")
    async def plex_check(pin_id: int, request: Request, ref: str | None = None):
        nonce = request.cookies.get(PIN_COOKIE, "")
        bound = pins.get(nonce)
        if not bound or bound[0] != pin_id:
            raise HTTPException(400, "This sign-in expired. Start again.")
        acct = svc.plex()
        try:
            token = await acct.check_pin(pin_id)
            if not token:
                return {"pending": True}
            info = await acct.user_info(token)
        except (PlexError, httpx.HTTPError):
            raise HTTPException(502, PLEX_DOWN)
        pins.pop(nonce, None)
        code = (ref or "").strip().upper()
        outcome, cookie = await svc.begin(info, token, client_ip(request), ref=code if re.fullmatch(r"[A-Z0-9]{4,12}", code) else None)
        if outcome == "noemail":
            raise HTTPException(400, "Your Plex account has no email address. Add one in Plex, then try again.")
        if outcome == "disabled":
            raise HTTPException(403, "Your access has been turned off. Contact us to turn it back on.")
        if outcome in CLOSED_WORDS:
            return {"step": "closed", "reason": outcome, "message": CLOSED_WORDS[outcome]}
        if outcome != "go":
            return {"step": outcome}   # member, or paying
        resp = JSONResponse(svc.view(svc.by_cookie(cookie)))
        resp.set_cookie(COOKIE, cookie, max_age=COOKIE_TTL, httponly=True, samesite="lax", path=COOKIE_PATH, secure=secure(request))
        resp.delete_cookie(PIN_COOKIE, path=COOKIE_PATH)
        return resp

    @r.get("/api/signup/status")
    async def status(request: Request):
        row = svc.by_cookie(request.cookies.get(COOKIE))
        # The page asks every few seconds. Stripe and plex.tv are asked less often than that, and less often still
        # after a failed try, so a short plex.tv hiccup does not count as three failures and page the admins.
        # (The gap is checked again inside advance, under the sign-up's lock, so two tabs do not count double.)
        if row and row["state"] in IN_FLIGHT:
            gap = 5 if row["state"] == "checkout_open" else min(60, 3 + 10 * int(row["attempts"] or 0))
            row = await svc.advance(row["id"], min_gap=gap)
        if row and row["state"] == "active" and not row["ready_at"]:
            svc.prepare_soon(row["id"])
        return svc.view(row)

    @r.post("/api/signup/checkout")
    async def checkout(request: Request):
        row = mine(request)
        if throttled("signup-pay:" + row["id"], limit=30, window=600):
            raise HTTPException(429, "Too many tries. Wait a few minutes.")
        record_failure("signup-pay:" + row["id"])
        try:
            out = await svc.checkout(row, str(request.base_url))
        except SignupClosed as e:
            raise HTTPException(409, CLOSED_WORDS[e.reason])
        except (StripeError, httpx.HTTPError) as e:
            log.warning("Sign-up %s: Stripe would not open a checkout: %s", row["id"], e)
            raise HTTPException(502, "We could not open the payment form. Please try again in a minute.")
        if out.get("paid"):
            row = await svc.advance(row["id"])
            v = svc.view(row)
            if v["step"] == "pay":   # the form was finished but Stripe could not be asked just now: the page waits, it does not show a second form
                v = {**v, "step": "working", "confirming": True, "stuck": False, "accept": False}
            return {"paid": True, **v}
        return {"client_secret": out["client_secret"], "publishable_key": svc.settings()["publishable_key"]}

    @r.post("/api/signup/finish")
    def finish(request: Request):
        """They are on the server: sign them in to the dashboard, as Sign in with Plex would."""
        row = mine(request)
        if row["state"] != "active":
            raise HTTPException(409, "Your sign-up is not finished yet.")
        user = svc.directory.get_user(row["plex_id"])
        if not user or user.get("disabled"):
            raise HTTPException(403, "Your access to this dashboard has been turned off.")
        session = new_session(svc.directory, "plex", row["plex_id"])
        if on_member:
            on_member(request, row, session)
        svc._set(row["id"], token_hash=None)
        resp = JSONResponse({"ok": True})
        set_cookie(resp, request, session)
        resp.delete_cookie(COOKIE, path=COOKIE_PATH)
        return resp

    # ----- admins: Settings, Sign-up (main.py also turns everyone else away from /api/settings) -----
    async def overview() -> dict:
        s = svc.settings()
        servers = [{"id": x["id"], "name": x["name"], "enabled": bool(x["enabled"]), "linked": bool(x.get("machine_id") and svc.owner(x))}
                   for x in svc.store.list_servers()]
        return {**s, "problems": svc.problems(s), "capacity": await svc.capacity() if s["server_id"] is not None else None,
                "servers": servers, "counts": svc.counts(), "rows": svc.rows(), "plex_limit": PLEX_LIMIT}

    @r.get("/api/settings/signup")
    async def get_settings(request: Request):
        admin(request)
        return await overview()

    @r.put("/api/settings/signup")
    async def put_settings(body: SettingsIn, request: Request):
        admin(request)
        set_ = svc.store.set_setting
        if body.stripe_key is not None and body.stripe_key.strip():
            key = body.stripe_key.strip()
            if not key.startswith(("rk_", "sk_")):
                raise HTTPException(422, "That does not look like a Stripe secret key. Use a restricted key (rk_live_...).")
            try:
                await SignupStripe(key, svc.http).prices()
            except StripeError as e:
                raise HTTPException(422, f"Stripe refused the key: {e}")
            set_("signup_stripe_key", key)
        if body.publishable_key is not None:
            pk = body.publishable_key.strip()
            if pk and not pk.startswith("pk_"):
                raise HTTPException(422, "The publishable key starts with pk_.")
            set_("signup_publishable_key", pk or None)
        if body.server_id is not None:
            srv = svc.store.get_server(body.server_id)
            if not srv:
                raise HTTPException(404, "No such server.")
            if not srv["enabled"] or not srv.get("machine_id") or not svc.owner(srv):
                raise HTTPException(422, f"{srv['name']} is turned off, or the Plex account that owns it is not linked.")
            if svc.settings()["server_id"] != body.server_id and body.sections is None:
                set_("signup_sections", "[]")   # another server's library ids mean nothing here
            set_("signup_server_id", str(body.server_id))
            svc._capacity = None
        if body.sections is not None:
            srv = svc.server()
            own = svc.owner(srv)
            if not srv or not own:
                raise HTTPException(422, "Choose the server first.")
            try:
                known = {x["id"] for x in await svc.plex().server_sections(own[1], srv["machine_id"])}
            except (PlexError, httpx.HTTPError) as e:
                raise HTTPException(502, f"Could not read the libraries from Plex: {e}")
            picked = [str(x) for x in dict.fromkeys(body.sections)]
            if not picked or any(x not in known for x in picked):
                raise HTTPException(422, "Choose at least one library, all from this server.")
            set_("signup_sections", json.dumps(picked))
        if body.price_id is not None:
            pid = body.price_id.strip()
            if not pid:
                set_("signup_price_id", None)
                set_("signup_plan", None)
            else:
                try:
                    plan = plan_of(await svc.stripe().price(pid))
                except StripeError as e:
                    raise HTTPException(422, f"Stripe does not know that price: {e}")
                if not plan["active"] or not plan["recurring"]:
                    raise HTTPException(422, "Choose an active price that repeats (monthly or yearly).")
                set_("signup_price_id", pid)
                set_("signup_plan", json.dumps(plan))
        if body.cap is not None:
            set_("signup_cap", str(body.cap))
        if body.support is not None:
            set_("signup_support", body.support.strip() or None)
        if body.testers is not None:
            set_("signup_testers", body.testers.strip().lower() or None)
        if body.enabled is not None:
            if body.enabled and svc.problems():
                raise HTTPException(422, "Sign-up is not ready to turn on: " + " ".join(svc.problems()))
            set_("signup_enabled", "1" if body.enabled else None)
        elif svc.settings()["enabled"] and svc.problems():
            set_("signup_enabled", None)   # a change that breaks the setup also closes the door
        if on_change:
            on_change(request, "Changed the sign-up settings")
        return await overview()

    @r.get("/api/settings/signup/libraries")
    async def libraries(request: Request, server_id: int):
        admin(request)
        srv = svc.store.get_server(server_id)
        own = svc.owner(srv)
        if not srv or not own or not srv.get("machine_id"):
            raise HTTPException(422, "Link the Plex account that owns this server first.")
        try:
            return {"libraries": await svc.plex().server_sections(own[1], srv["machine_id"])}
        except (PlexError, httpx.HTTPError) as e:
            raise HTTPException(502, f"Could not read the libraries from Plex: {e}")

    @r.get("/api/settings/signup/prices")
    async def prices(request: Request):
        admin(request)
        try:
            rows = [plan_of(p) for p in await svc.stripe().prices()]
        except StripeError as e:
            raise HTTPException(502, f"Stripe: {e}")
        return {"prices": sorted([p for p in rows if p["recurring"]], key=lambda p: (p["amount"], p["id"]))}

    @r.post("/api/settings/signup/test")
    async def test(request: Request):
        """Proves the setup without charging anyone: opens a checkout and closes it at once, and reads the server's
        libraries and how full it is."""
        admin(request)
        s = svc.settings()
        out: dict = {"stripe": None, "plex": None, "capacity": None}
        try:
            tid = "test-" + secrets.token_urlsafe(8)
            sess = await svc.stripe().create_checkout(tid, 1, s["price_id"] or "", "signup-test@example.com", {"signup_test": "1"},
                                                      str(request.base_url).rstrip("/") + "/signup.html", int(time.time()) + 1900)
            try:
                await svc.stripe().get_checkout(sess["id"])   # the same read that later proves a payment (needs Subscriptions: Read)
            finally:
                await svc.stripe().expire_checkout(sess["id"])
            out["stripe"] = {"ok": True, "livemode": bool(sess.get("livemode"))}
        except StripeError as e:
            out["stripe"] = {"ok": False, "error": str(e)}
        srv = svc.server(s["server_id"])
        own = svc.owner(srv)
        if not srv or not own:
            out["plex"] = {"ok": False, "error": "The server's owner account is not linked."}
        else:
            try:
                libs = await svc.plex().server_sections(own[1], srv["machine_id"])
                gone = [x for x in s["sections"] if x not in {y["id"] for y in libs}]
                out["plex"] = {"ok": not gone and bool(s["sections"]), "server": srv["name"],
                               "sharing": [y["title"] for y in libs if y["id"] in s["sections"]],
                               "not_sharing": [y["title"] for y in libs if y["id"] not in s["sections"]],
                               "error": "A chosen library is no longer on the server." if gone else None}
            except (PlexError, httpx.HTTPError) as e:
                out["plex"] = {"ok": False, "error": str(e) or type(e).__name__}
            out["capacity"] = await svc.capacity(fresh=True)
        return out

    @r.post("/api/settings/signup/{sid}/retry")
    async def retry(sid: str, request: Request):
        admin(request)
        row = svc.get(sid)
        if not row:
            raise HTTPException(404, "No such sign-up.")
        if row["state"] not in IN_FLIGHT:
            raise HTTPException(409, "There is nothing to retry for this sign-up.")
        svc._set(sid, attempts=0, invites=0)   # a person looked: the automatic limits start again
        after = await svc.advance(sid)
        if not after:
            raise HTTPException(404, "No such sign-up.")
        return {"row": svc.admin_row(after)}

    @r.delete("/api/settings/signup/{sid}")
    def forget(sid: str, request: Request, force: bool = False):
        """Removes the record here only. Nothing changes at Stripe or on Plex."""
        admin(request)
        row = svc.get(sid)
        if not row:
            raise HTTPException(404, "No such sign-up.")
        if row["state"] in ("paid", "invited") and not force:
            raise HTTPException(409, "This person has paid and is not on the server yet. Retry it, or remove it anyway.")
        if svc.notifier is not None and row["alerted"]:
            svc.notifier.withdraw(ADMINS, f"signup:stuck:{sid}")
        svc.delete(sid)
        return {"ok": True}

    return r
