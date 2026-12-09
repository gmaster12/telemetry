"""Greystar Telemetry: API + static dashboard."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import sample
from .activity import Activity
from .auth import (SECTION_KEYS, SECTIONS, SESSION_COOKIE, Principal, add_books_section, add_mystreams_section, add_requests_section, admin_plex_email, check_password, default_sections,
                   is_admin_email,
                   end_session, hash_password, new_session, password_problem, plex_principal, principal_for, record_failure,
                   set_cookie, throttled, user_sections)
from .config import DB_PATH, WEB_DIR, ServerCfg, env
from .arr import Arr, ArrError
from .billing import MANUAL_PAID_MAX_DAYS, StripeClient
from .cleanup import Cleanup
from .globe import SAMPLE_SERVERS, GeoDB, Globe, SampleGlobe
from .netdata import NetdataClient
from .notify import Notifier, make_router as notify_router
from .push import CHOICES as PUSH_CHOICES, Push
from .onplex import OnPlex
from .plex import PlexAccount, PlexClient
from .poller import Poller
from . import request_log
from .media import Media
from .emby import EmbyAuth, EmbyError, member_id as emby_member_id
from .emby_plays import SERVER as EMBY_SERVER, EmbyPlays
from .backup import Backups
from .request_state import LOG_GROUPS, RequestStatus
from .requests_api import IMAGES, make_router
from .secrets import SecretBox
from .seerr import Requests, SeerrError
from .signup import Signup, make_router as signup_router
from .referrals import Referrals, make_router as referrals_router
from .store import Directory, Store

logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("telemetry")

box = SecretBox()
store = Store(DB_PATH, box)
directory = Directory(store)
poller = Poller(store)
seerr = Requests(store, poller.http)
media = Media(store, poller.http)
emby = EmbyAuth(env("EMBY_URL"), env("EMBY_API_KEY"), poller.http)
if emby.enabled():
    poller.emby_plays = EmbyPlays(emby, directory, store)
arr = Arr(store, poller.http)
onplex = OnPlex(store, seerr, poller)
# Where a request stands, asked of Radarr/Sonarr and Plex the same way everywhere (app/request_state.py)
status = RequestStatus(seerr, arr, onplex)
cleanup = Cleanup(store, seerr, arr, poller, status=status)
# Activity log (admins only): sign-ins and what people did while signed in (app/activity.py).
activity = Activity(store, directory, lambda request: _client_ip(request), is_admin_email)
# Live streams globe (admin card): stream starts by city. The location database sits next to the SQLite file.
geo = GeoDB(Path(DB_PATH).parent / "geo", poller.http)
globe = Globe(geo, directory.starts_since)
sample_globe = SampleGlobe()
poller.globe = globe
# Notifications and the Welcome back sheet (Glenn's pick A, Nov 14 2026; app/notify.py)
backups = Backups(store)   # nightly copies of the database in data/backups (Glenn's pick K2A)
notifier = Notifier(store, seerr=seerr, arr=arr, media=media, billing=poller.billing, directory=directory, poller=poller, cleanup=cleanup,
                    status=status, backups=backups)


def _push_admin(kind: str, wid: str) -> bool:
    """Is this device's owner an admin right now (gets the shared admin notices)."""
    if kind == "local":
        return directory.get_admin_by_id(int(wid)) is not None if str(wid).isdigit() else False
    u = directory.get_user(wid) if kind == "plex" else None
    return bool(u and not u.get("disabled") and is_admin_email(u.get("email")))


push = Push(store, poller.http, _push_admin)   # phones and computers (app/push.py)
notifier.push = push
# Sign-up (app/signup.py): Plex account, Stripe subscription, then an automatic invite to one server.
signup = Signup(store, directory, poller.http, lambda: client_id(), billing=poller.billing)
signup.notifier = notifier
signup.poller = poller
signup.requests = seerr   # the new member's Requests account is made while the last sign-up screen waits
# Refer a friend (app/referrals.py): personal sign-up links, the 60-day count, rewards for Glenn to apply by hand.
referrals = Referrals(store, directory, billing=poller.billing, http=poller.http, client_id=lambda: client_id())
referrals.notifier = notifier
add_requests_section(store)
add_mystreams_section(store)
add_books_section(store)


def client_id() -> str:
    cid = store.get_setting("plex_client_id")
    if not cid:
        cid = f"greystar-telemetry-{uuid.uuid4()}"
        store.set_setting("plex_client_id", cid)
    return cid


@asynccontextmanager
async def lifespan(app: FastAPI):
    poller.client_id = client_id()
    task = asyncio.create_task(poller.run())
    sweep = asyncio.create_task(cleanup.loop())
    geo_task = asyncio.create_task(globe.loop())
    notes = asyncio.create_task(notifier.loop())
    copies = asyncio.create_task(backups.loop())
    joins = asyncio.create_task(signup.loop())
    refs = asyncio.create_task(referrals.loop())
    yield
    refs.cancel()
    joins.cancel()
    copies.cancel()
    notes.cancel()
    task.cancel()
    sweep.cancel()
    geo_task.cancel()


app = FastAPI(title="Greystar Telemetry", lifespan=lifespan, docs_url=None, redoc_url=None)


# ---------- security headers ----------
# Scripts only from this site (no inline scripts, no eval). Inline styles stay allowed: the page sets
# many style attributes, and styles cannot run code. Posters come from TMDB for Requests.
def _origin(url: str | None) -> str | None:
    from urllib.parse import urlparse
    u = urlparse(url or "")
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else None


_IMG_EXTRA = " ".join(sorted({"https://image.tmdb.org", _origin(env("SEERR_IMAGE_BASE")) or "https://image.tmdb.org"}))
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       f"img-src 'self' data: blob: {_IMG_EXTRA}; media-src 'self' blob:; font-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; frame-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


def csp() -> str:
    """The page may frame exactly one outside site: the Greystar media site, while Books & comics is on."""
    origin = media.frame_origin()
    return CSP.replace("frame-src 'none'", f"frame-src {origin}") if origin else CSP
PERMISSIONS = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()"
# The sign-up page alone shows Stripe's payment form (web/signup.html), so it alone may load Stripe's script and
# frame, and use the browser's payment feature. Every other page keeps the strict headers above.
_STRIPE = "https://js.stripe.com https://*.js.stripe.com https://checkout.stripe.com"
SIGNUP_CSP = (CSP.replace("script-src 'self'", f"script-src 'self' {_STRIPE}")
              .replace("connect-src 'self'", "connect-src 'self' https://api.stripe.com https://checkout.stripe.com")
              .replace("frame-src 'none'", f"frame-src {_STRIPE} https://hooks.stripe.com")
              .replace("img-src 'self'", "img-src 'self' https://*.stripe.com"))
SIGNUP_PERMISSIONS = PERMISSIONS.replace("payment=()", 'payment=(self "https://js.stripe.com" "https://checkout.stripe.com")')


# ---------- auth ----------
PUBLIC_PATHS = {"/healthz", "/login.html", "/login.js", "/system.css", "/manifest.webmanifest", "/favicon.ico", "/sw.js",
                "/signup.html", "/signup.js", "/signup.css"}
PUBLIC_PREFIXES = ("/assets/", "/vendor/", "/api/auth/", "/api/signup/", "/r/")   # /r/<code>: a member's sign-up link


@app.middleware("http")
async def session_auth(request: Request, call_next):
    path = request.url.path
    p = principal_for(request, store, directory)
    request.state.principal = p
    if request.method not in ("GET", "HEAD", "OPTIONS") and path.startswith("/api/") and request.headers.get("x-requested-with") != "greystar":
        return JSONResponse({"detail": "Missing X-Requested-With header."}, status_code=403)
    public = path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)
    if p is None and not public:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Sign in required."}, status_code=401)
        return RedirectResponse("/login.html", status_code=302)
    if p is not None and path in ("/login.html", "/signup.html"):
        return RedirectResponse("/", status_code=302)
    if path.startswith("/api/settings") and not (p and p.is_admin):
        return JSONResponse({"detail": "Administrators only."}, status_code=403)
    resp = await call_next(request)
    if p is not None and path.startswith("/api/"):
        activity.after(request, p, resp.status_code)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    if path == "/signup.html":
        resp.headers["Content-Security-Policy"] = SIGNUP_CSP
        resp.headers["Permissions-Policy"] = SIGNUP_PERMISSIONS
    resp.headers.setdefault("Content-Security-Policy", csp())
    resp.headers.setdefault("Permissions-Policy", PERMISSIONS)
    resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")  # the Plex sign-in opens in a popup
    if path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    elif path == "/" or path.endswith((".html", ".js", ".css", ".webmanifest")):
        # Always revalidate the page and its code, so an update shows up on the next load
        # instead of mixing a new page with old cached scripts.
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def me(request: Request) -> Principal:
    p = request.state.principal
    if p is None:
        raise HTTPException(401, "Sign in required.")
    return p


def need(request: Request, section: str) -> Principal:
    p = me(request)
    if not p.can(section):
        raise HTTPException(403, "You do not have access to this section.")
    return p


def admin(request: Request) -> Principal:
    p = me(request)
    if not p.is_admin:
        raise HTTPException(403, "Administrators only.")
    return p


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------- data for the dashboard ----------
def wrap(rows: list, is_sample: bool) -> dict:
    return {"rows": rows, "sample": is_sample, "updated": poller.last_poll}


def see_streams(request: Request) -> Principal:
    """Everyone's streams (`streams`) or only your own (`mystreams`)."""
    p = me(request)
    if not (p.can("streams") or p.can("mystreams")):
        raise HTTPException(403, "You do not have access to this section.")
    return p


def public_health(server_id: int) -> dict:
    """A server's health record as Settings and /api/status show it (app/poller.py `health`, by id)."""
    h = poller.health_of(server_id)
    return {"online": h["online"], "answering": h["answering"], "misses": h["misses"], "since": h["since"],
            "error": h["error"], "ok_at": h["ok_at"]}


def own_streams(p: Principal, rows: list[dict]) -> list[dict]:
    """Streams on this person's own Plex account. Plex reports a server's owner as local account 1."""
    if not p.member:
        return []
    me_id = str(p.subject)
    return [r for r in rows if str(r.get("user_id") or "") == me_id
            or (str(r.get("user_id") or "") == "1" and poller.owner_for(r.get("server_id")) == me_id)]


def visible_streams(p: Principal) -> list[dict]:
    rows = sample.streams() if poller.cfg.use_sample else poller.streams
    return rows if p.can("streams") else own_streams(p, rows)


@app.get("/api/streams")
def api_streams(request: Request):
    p = see_streams(request)
    return wrap(visible_streams(p), poller.cfg.use_sample)


@app.get("/api/servers")
def api_servers(request: Request):
    need(request, "servers")
    if poller.cfg.use_sample:
        return wrap(sample.servers(), True)
    return wrap(poller.servers_view(), False)


@app.get("/api/bandwidth")
def api_bandwidth(request: Request):
    need(request, "bandwidth")
    if poller.cfg.use_sample:
        return wrap(sample.bandwidth(), True)
    return wrap(store.bandwidth_last_hour([s.id for s in poller.cfg.servers if s.enabled]), False)


_daily_cache: dict[tuple, tuple[float, list]] = {}


@app.get("/api/bandwidth/daily")
def api_bandwidth_daily(request: Request, tz: int = 0):
    """Peak bandwidth per day, last 7 days. tz: viewer's offset from UTC in minutes.
    It reads up to a week of per-minute history, so the answer is kept for a minute."""
    need(request, "bandwidth")
    tz = max(-840, min(840, tz))
    if poller.cfg.use_sample:
        return wrap(sample.bandwidth_daily(tz), True)
    ids = tuple(s.id for s in poller.cfg.servers if s.enabled)
    key, now = (tz, ids), time.time()
    hit = _daily_cache.get(key)
    if not hit or now - hit[0] > 60:
        hit = (now, store.bandwidth_daily(list(ids), tz))
        _daily_cache.clear()
        _daily_cache[key] = hit
    return wrap(hit[1], False)


@app.get("/api/viewing")
def api_viewing(request: Request, tz: int = 0):
    """tz: viewer's offset from UTC in minutes (JavaScript's -getTimezoneOffset())."""
    need(request, "viewing")
    if poller.cfg.use_sample:
        return wrap(sample.viewing(), True)
    return wrap(store.viewing_week(max(-840, min(840, tz))), False)


@app.get("/api/globe")
def api_globe(request: Request, after: int | None = None, trail_since: int | None = None):
    """Live streams globe (admin card): stream starts since `after` (none on the first call, so streams already
    playing do not ping), each only {id, at, label, lat, lon}: a random id, a city label and the city's centre.
    Never a name, a Plex id or an IP. Plus how many streams started in the last hour, the streams playing now
    (`active`: id, label, lat, lon, type, server) and the server names in Settings order (`servers`, for colours)."""
    admin(request)
    g = sample_globe if poller.cfg.use_sample else globe
    out = g.since(after)
    servers = SAMPLE_SERVERS if poller.cfg.use_sample else [s.name for s in poller.cfg.servers if s.enabled]
    extra = {"trail": g.trail(trail_since)} if trail_since is not None else {}
    return {**out, "last_hour": g.last_hour(), "active": g.active(), "servers": servers,
            "sample": poller.cfg.use_sample, "geo": geo.status(), **extra}


@app.get("/api/status")
def api_status(request: Request):
    admin(request)
    cfg = poller.cfg
    return {
        "sample": cfg.use_sample,
        "last_poll": poller.last_poll,
        "history_minutes": store.history_minutes(),
        "servers": [{"id": s.id, "name": s.name, "enabled": s.enabled, **public_health(s.id)} for s in cfg.servers],
        "netdata": {"mode": cfg.netdata.mode, "error": poller.netdata_error, "ok_at": poller.netdata_ok_at},
        "users": {"synced_at": poller.users_synced_at or None, "error": poller.users_sync_error},
        "clips": poller.clips.status(),
        "backups": {k: v for k, v in backups.status().items() if k != "files"},
    }


@app.get("/api/clip/{server_id}/{rating_key}")
def api_clip(request: Request, server_id: int, rating_key: str):
    """A short silent looping clip for a stream card (app/clips.py). Supports range requests, which Safari needs."""
    v = see_streams(request)
    if not v.can("streams") and not any(r.get("rating_key") == rating_key for r in visible_streams(v)):
        raise HTTPException(404)
    p = poller.clips.path(server_id, rating_key)
    if not p.exists():
        raise HTTPException(404)
    poller.clips.touch(p)
    return FileResponse(p, media_type="video/mp4", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/emby/poster/{item_id}")
async def api_emby_poster(request: Request, item_id: str):
    """An Emby cover for watch history (emby_plays.py)."""
    p = me(request)
    if not (p.can("streams") or p.can("mystreams") or p.can("history")):
        raise HTTPException(403, "You do not have access to this section.")
    if not emby.enabled() or not item_id.isalnum() or len(item_id) > 40:
        raise HTTPException(404)
    got = await emby.image(item_id)
    if not got:
        raise HTTPException(404)
    return Response(got[0], media_type=got[1], headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/poster/{server_id}/{rating_key}")
async def api_poster(request: Request, server_id: int, rating_key: str):
    p = me(request)
    if not (p.can("streams") or p.can("mystreams") or p.can("history")):  # posters appear on stream cards and in watch history
        raise HTTPException(403, "You do not have access to this section.")
    s = next((x for x in poller.cfg.servers if x.id == server_id), None)
    if not s:
        raise HTTPException(404)
    path = poller.art.get((server_id, rating_key)) or directory.art_for(server_id, rating_key)
    if not path:
        raise HTTPException(404)
    client = poller.client(s)
    try:
        data, ctype = await client.image(path)
    except Exception:
        # The saved cover path can go stale (the item was re-added and got new art): ask Plex for the
        # item's cover now before giving up. The page shows a placeholder when this fails too.
        try:
            meta = await client.metadata(rating_key)
            fresh = (meta.get("grandparentThumb") or meta.get("thumb")) if meta.get("type") == "episode" else meta.get("thumb")
            if not fresh or fresh == path:
                raise HTTPException(404)
            data, ctype = await client.image(fresh)
            poller.art[(server_id, rating_key)] = fresh
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404)
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})


# ---------- settings ----------
class ServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    plex_url: str = Field(min_length=8, max_length=300)
    token: str | None = Field(default=None, max_length=200)
    machine_id: str | None = None
    max_streams: int = Field(default=8, ge=1, le=200)
    capacity_mbps: float = Field(default=1000, gt=0, le=100000)
    netdata_node: str | None = Field(default=None, max_length=120)
    netdata_agent_url: str | None = Field(default=None, max_length=300)
    enabled: bool = True


class ServerPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    plex_url: str | None = Field(default=None, min_length=8, max_length=300)
    token: str | None = Field(default=None, max_length=200)
    max_streams: int | None = Field(default=None, ge=1, le=200)
    capacity_mbps: float | None = Field(default=None, gt=0, le=100000)
    netdata_node: str | None = Field(default=None, max_length=120)
    netdata_agent_url: str | None = Field(default=None, max_length=300)
    enabled: bool | None = None


class TestIn(BaseModel):
    plex_url: str
    token: str | None = None
    machine_id: str | None = None
    server_id: int | None = None


class NetdataIn(BaseModel):
    mode: str = Field(pattern="^(cloud|agent|off)$")
    space_id: str | None = None
    room_id: str | None = None
    token: str | None = Field(default=None, max_length=400)
    cpu_context: str | None = None
    net_context: str | None = None
    net_out_dimension: str | None = None


class GeneralIn(BaseModel):
    hot_cpu_pct: float = Field(ge=10, le=100)


def _clean_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(422, "Plex URL must start with http:// or https://")
    return url


async def _account_token_for(machine_id: str | None) -> tuple[str | None, str | None]:
    """(server access token, owner plex id) from whichever linked Plex account owns the server."""
    accounts = store.account_tokens()
    if not machine_id:
        return (accounts[0][1], accounts[0][0]["plex_id"]) if len(accounts) == 1 else (None, None)
    acct = PlexAccount(poller.http, client_id())
    for a, tok in accounts:
        try:
            for srv in await acct.servers(tok):
                if srv["machine_id"] == machine_id:
                    return srv["token"] or tok, a["plex_id"] if srv.get("owned") else None
        except Exception:
            continue
    return None, None


async def _test_plex(url: str, token: str | None) -> dict:
    if not token:
        raise HTTPException(422, "No Plex token. Sign in with Plex or paste a token.")
    c = PlexClient(ServerCfg(id=0, name="test", plex_url=url, token=token), poller.http)
    try:
        ident = await c.identity()
        sessions = await c.sessions()
    except Exception as e:
        raise HTTPException(502, f"Could not reach Plex at {url}: {e}")
    return {"ok": True, "friendly_name": ident.get("friendlyName"), "version": ident.get("version"),
            "machine_id": ident.get("machineIdentifier"), "sessions": len(sessions)}


@app.get("/api/settings")
def get_settings():
    cfg = poller.cfg
    rows = store.list_servers()
    return {
        "servers": [{
            "id": r["id"], "name": r["name"], "plex_url": r["plex_url"], "has_token": bool(r["token_enc"]),
            "max_streams": r["max_streams"], "capacity_mbps": r["capacity_mbps"], "netdata_node": r["netdata_node"],
            "netdata_agent_url": r["netdata_agent_url"], "enabled": bool(r["enabled"]), "machine_id": r["machine_id"],
            "state": public_health(r["id"]),
        } for r in rows],
        "plex_accounts": [{"id": a["plex_id"], "username": a["username"], "name": a["title"] or a["username"], "email": a["email"],
                           "servers": [r["name"] for r in rows if r.get("owner_plex_id") == a["plex_id"]]} for a in store.list_accounts()],
        "plex_account_linked": bool(store.list_accounts()),
        "netdata": {
            "mode": cfg.netdata.mode, "space_id": cfg.netdata.space_id, "room_id": cfg.netdata.room_id,
            "has_token": bool(cfg.netdata.token), "cpu_context": cfg.netdata.cpu_context,
            "net_context": cfg.netdata.net_context, "net_out_dimension": cfg.netdata.net_out_dimension,
            "error": poller.netdata_error,
        },
        "hot_cpu_pct": cfg.hot_cpu_pct,
        "sample": cfg.use_sample,
        "auth_configured": True,
        "users_sync": {"synced_at": poller.users_synced_at or None, "error": poller.users_sync_error},
    }


# ---------- Settings, Dashboard Cards: which admin cards show, saved per admin account ----------
DASH_CARDS = [
    ("summary", "Transcoding, Buffering and Paused"),
    ("bandwidth", "Bandwidth"),
    ("servers", "Servers"),
    ("viewing", "When people watch"),
    ("globe", "Live streams globe"),
    ("capacity", "Server capacity"),
    ("streams", "Live streams"),
    ("users", "Users"),
    ("alerts", "Alerts"),
]
CARD_KEYS = [k for k, _ in DASH_CARDS]


def _cards_key(p: Principal) -> str:
    return f"cards_hidden:{p.kind}:{p.subject}"


def hidden_cards(p: Principal) -> list[str]:
    """Cards this admin turned off. Nothing saved (new or existing accounts): every card shows."""
    if not p.is_admin:
        return []
    try:
        saved = json.loads(store.get_setting(_cards_key(p)) or "[]")
    except ValueError:
        saved = []
    return [k for k in CARD_KEYS if k in saved]


class CardsIn(BaseModel):
    hidden: list[str] = Field(default_factory=list, max_length=len(CARD_KEYS))


@app.get("/api/settings/cards")
def get_cards(request: Request):
    p = admin(request)
    return {"cards": [{"key": k, "label": label} for k, label in DASH_CARDS], "hidden": hidden_cards(p)}


@app.put("/api/settings/cards")
def put_cards(body: CardsIn, request: Request):
    p = admin(request)
    hidden = [k for k in CARD_KEYS if k in set(body.hidden)]
    store.set_setting(_cards_key(p), json.dumps(hidden) if hidden else None)
    return {"cards": [{"key": k, "label": label} for k, label in DASH_CARDS], "hidden": hidden}


# ---------- Settings, Live streams globe: how the globe card moves, saved per admin account ----------
GLOBE_DEFAULTS = {"zoom": 5.0, "cruise": 1.0, "hold": 3, "many": "busy", "line": True, "outline": True, "label": True,
                  "speed": 75, "rest": "am", "color": "type", "join_km": 130, "rings": True,
                  "night": False, "trail": False, "quiet": False}


class GlobeIn(BaseModel):
    zoom: float = Field(GLOBE_DEFAULTS["zoom"], ge=1, le=6)          # how far a new stream zooms in (1 = off)
    cruise: float = Field(GLOBE_DEFAULTS["cruise"], ge=1, le=4)      # zoom kept while it turns (1 = whole globe)
    hold: Literal[2, 3, 5] = GLOBE_DEFAULTS["hold"]                  # seconds zoomed in on a new stream
    many: Literal["busy", "each"] = GLOBE_DEFAULTS["many"]
    line: bool = GLOBE_DEFAULTS["line"]
    outline: bool = GLOBE_DEFAULTS["outline"]
    label: bool = GLOBE_DEFAULTS["label"]
    speed: Literal[0, 20, 30, 45, 60, 75, 120, 180, 240] = GLOBE_DEFAULTS["speed"]  # seconds a turn; 0 = still
    rest: Literal["am", "eu", "as", "busy"] = GLOBE_DEFAULTS["rest"]
    color: Literal["type", "server"] = GLOBE_DEFAULTS["color"]
    join_km: Literal[0, 50, 130, 300] = GLOBE_DEFAULTS["join_km"]
    rings: bool = GLOBE_DEFAULTS["rings"]
    night: bool = GLOBE_DEFAULTS["night"]
    trail: bool = GLOBE_DEFAULTS["trail"]
    quiet: bool = GLOBE_DEFAULTS["quiet"]


def _globe_key(p: Principal) -> str:
    return f"globe:{p.kind}:{p.subject}"


def globe_settings(p: Principal) -> dict | None:
    """This admin's globe settings, defaults filled in. None for viewers (they never get the globe)."""
    if not p.is_admin:
        return None
    try:
        saved = json.loads(store.get_setting(_globe_key(p)) or "{}")
        return GlobeIn(**{**GLOBE_DEFAULTS, **{k: v for k, v in saved.items() if k in GLOBE_DEFAULTS}}).model_dump()
    except (ValueError, TypeError):
        return dict(GLOBE_DEFAULTS)


@app.get("/api/settings/globe")
def get_globe_settings(request: Request):
    p = admin(request)
    return {"settings": globe_settings(p), "defaults": GLOBE_DEFAULTS}


@app.put("/api/settings/globe")
def put_globe_settings(body: GlobeIn, request: Request):
    p = admin(request)
    data = body.model_dump()
    changed = {k: v for k, v in data.items() if v != GLOBE_DEFAULTS[k]}
    store.set_setting(_globe_key(p), json.dumps(changed) if changed else None)
    return {"settings": data, "defaults": GLOBE_DEFAULTS}


@app.get("/api/settings/summary")
async def settings_summary():
    """One small call for the Settings home: what is set up, what is working and what needs a look."""
    cfg = poller.cfg
    rows = store.list_servers()
    enabled = [r for r in rows if r["enabled"]]
    view = sample.servers() if cfg.use_sample else poller.servers_view()
    offline, errors = [], []
    for r in enabled:
        st = poller.health_of(r["id"])
        if not st["online"] and (st["since"] is not None or st["misses"]):   # down, not merely not polled yet
            offline.append(r["name"])
            if st.get("error"):
                errors.append({"name": r["name"], "error": str(st["error"])[:200]})
    online = sum(1 for r in enabled if poller.health_of(r["id"])["online"])
    unlinked = [r["name"] for r in enabled if not (r["netdata_node"] if cfg.netdata.mode == "cloud" else r["netdata_agent_url"])] \
        if cfg.netdata.mode != "off" else []
    people = store.db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(sections IS NOT NULL), 0) AS custom, COALESCE(SUM(disabled), 0) AS off FROM users").fetchone()
    imported = store.get_setting("history_imported_at")
    has_key = bool(store.get_setting("stripe_key"))
    counts = poller.billing.counts() if has_key else {}
    return {
        "sample": cfg.use_sample,
        "servers": {"total": len(rows), "enabled": len(enabled), "online": online, "offline": offline, "errors": errors,
                    "list": [{"name": v["server"], "status": v.get("status")} for v in view][:24]},
        "accounts": len(store.list_accounts()),
        "netdata": {"mode": cfg.netdata.mode, "error": poller.netdata_error, "unlinked": unlinked,
                    "reporting": sum(1 for v in view if v.get("cpu_known")), "of": len(view)},
        "alerts": {"hot_cpu_pct": cfg.hot_cpu_pct, "hot": [v["server"] for v in view if v.get("status") == "Degraded"]},
        "access": {"people": people["n"], "custom": people["custom"], "off": people["off"],
                   "admins": len(directory.list_admins()), "synced_at": poller.users_synced_at or None,
                   "sync_error": poller.users_sync_error, "history_imported_at": int(imported) if imported else None},
        "billing": {"connected": has_key, "full_key": has_key and full_stripe_key(), "synced_at": poller.billing_synced_at or None, "error": poller.billing_error,
                    "customers": counts.get("customers", 0), "unmatched": counts.get("unmatched", 0)},
        "requests": await requests_summary(),
        "books": media.settings(),
        "arr": {k: {"url": v["url"], "has_key": v["has_key"], "error": v["error"]} for k, v in arr.settings().items()},
        "cleanup": {**cleanup.settings(), "due": cleanup.due_count()},
        "backups": {k: v for k, v in backups.status().items() if k not in ("files", "folder")},
        "signup": {"enabled": signup.settings()["enabled"], "ready": not signup.problems(), "counts": signup.counts(),
                   "server": (signup.server() or {}).get("name"), "mode": signup.settings()["mode"]},
        "referrals": {"pending": referrals.pending(), "error": referrals.last_error},
    }


@app.get("/api/settings/backups")
def get_backups():
    """The nightly database copies (app/backup.py): when, how many, any error. Names and sizes only."""
    return backups.status()


@app.post("/api/settings/backups/run")
async def run_backup():
    try:
        made = await backups.run_now()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"The copy failed: {e}")
    return {"ok": True, **made, **backups.status()}


async def requests_summary() -> dict:
    if not seerr.configured():
        return {"connected": False, "error": None, "pending": None, "links": 0, "log": seerr.log_counts(), "needs_you": seerr.help.needs_count()}
    pending = None
    try:
        pending = (await asyncio.wait_for(seerr.get("/request/count", ttl=60), 6) or {}).get("pending")
        seerr.last_error = None
    except (SeerrError, asyncio.TimeoutError) as e:
        seerr.last_error = getattr(e, "message", None) or "Seerr did not answer in time."
    return {"connected": True, "error": seerr.last_error, "pending": pending, "links": len(seerr.links()), "log": seerr.log_counts(),
            "needs_you": seerr.help.needs_count()}


@app.post("/api/settings/servers/test")
async def test_server(body: TestIn):
    token = body.token
    if not token and body.server_id:
        s = next((x for x in poller.cfg.servers if x.id == body.server_id), None)
        token = s.token if s else None
    if not token:
        token, _ = await _account_token_for(body.machine_id)
    return await _test_plex(_clean_url(body.plex_url), token)


@app.post("/api/settings/servers")
async def add_server(body: ServerIn):
    url = _clean_url(body.plex_url)
    owner = None
    token = body.token
    if not token:
        token, owner = await _account_token_for(body.machine_id)
    info = await _test_plex(url, token)
    if any(r["name"].lower() == body.name.strip().lower() for r in store.list_servers()):
        raise HTTPException(409, f"A server named {body.name} already exists.")
    data = body.model_dump(exclude={"token"})
    data.update(name=body.name.strip(), plex_url=url, machine_id=body.machine_id or info.get("machine_id"), enabled=int(body.enabled))
    if owner:
        data["owner_plex_id"] = owner
    sid = store.add_server(data, token)
    before = store.remember_machine(sid, data.get("machine_id"))
    if before:  # the same Plex server was here before under another id (deleted and re-added): its history comes back
        store.move_history(before, sid)
    store.link_plays()
    poller.users_synced_at = 0  # learn the owner and who it is shared with
    poller.kick()
    poller.reload()
    return {"id": sid, **info}


@app.patch("/api/settings/servers/{server_id}")
async def update_server(server_id: int, body: ServerPatch):
    row = store.get_server(server_id)
    if not row:
        raise HTTPException(404)
    data = {k: v for k, v in body.model_dump(exclude={"token"}).items() if v is not None}
    if "plex_url" in data:
        data["plex_url"] = _clean_url(data["plex_url"])
    if "enabled" in data:
        data["enabled"] = int(data["enabled"])
    if "plex_url" in data or body.token:
        s = next((x for x in poller.cfg.servers if x.id == server_id), None)
        await _test_plex(data.get("plex_url", row["plex_url"]), body.token or (s.token if s else None))
    store.update_server(server_id, data, body.token)
    if data.get("name") and data["name"] != row["name"]:
        store.set_alias(row["name"], server_id)  # plays saved under the old name still belong here
    store.remember_machine(server_id, data.get("machine_id") or row.get("machine_id"))
    poller.reload()
    return {"ok": True}


@app.delete("/api/settings/servers/{server_id}")
def delete_server(server_id: int, move_to: int | None = None):
    """Delete a server. With move_to, its watch history (and covers) now belongs to that server, and its name
    becomes an alias of it. Without, the history keeps the old id, and re-adding the same Plex server (same
    machine id) links it back."""
    row = store.get_server(server_id)
    if not row:
        raise HTTPException(404)
    if move_to is not None:
        if move_to == server_id or not store.get_server(move_to):
            raise HTTPException(400, "Pick another server to move the history to.")
        store.move_history(server_id, move_to)
        store.set_alias(row["name"], move_to)
    else:
        store.set_alias(row["name"], server_id)
        store.remember_machine(server_id, row.get("machine_id"))
    store.delete_server(server_id)
    poller.reload()
    return {"ok": True}


@app.post("/api/settings/plex/link")
async def plex_link_start():
    return await PlexAccount(poller.http, client_id()).create_pin()


@app.get("/api/settings/plex/link/{pin_id}")
async def plex_link_check(pin_id: int):
    """Link one more Plex account (each server can belong to a different account)."""
    acct = PlexAccount(poller.http, client_id())
    token = await acct.check_pin(pin_id)
    if not token:
        return {"linked": False}
    info = await acct.user_info(token)
    store.save_account(info, token)
    poller.users_synced_at = 0  # load shared users right away
    poller.kick()
    poller.reload()
    return {"linked": True, "account": {"id": str(info["id"]), "name": info.get("title") or info.get("username"), "email": info.get("email")}}


@app.delete("/api/settings/plex/accounts/{plex_id}")
def plex_unlink(plex_id: str):
    """Unlink a Plex account. Its servers keep working with the tokens saved for them."""
    store.delete_account(plex_id)
    return {"ok": True}


@app.get("/api/settings/plex/discover")
async def plex_discover(account: str = ""):
    """Servers owned by the linked Plex accounts (or one of them)."""
    accounts = [x for x in store.account_tokens() if not account or x[0]["plex_id"] == account]
    if not accounts:
        raise HTTPException(409, "Link a Plex account first.")
    added = {r["machine_id"] for r in store.list_servers() if r["machine_id"]}
    out, errors = [], []
    acct = PlexAccount(poller.http, client_id())
    for a, tok in accounts:
        try:
            for s in await acct.servers(tok):
                if s.get("owned"):
                    out.append({k: v for k, v in s.items() if k != "token"} | {"added": s["machine_id"] in added,
                               "account": a["plex_id"], "account_name": a["title"] or a["username"] or a["email"]})
        except Exception as e:
            errors.append(f"{a.get('email') or a['plex_id']}: {e}")
    return {"servers": out, "errors": errors}


@app.put("/api/settings/netdata")
async def put_netdata(body: NetdataIn):
    store.set_setting("netdata_mode", body.mode)
    for key in ("space_id", "room_id", "cpu_context", "net_context", "net_out_dimension"):
        v = getattr(body, key)
        if v is not None:
            store.set_setting(f"netdata_{key}", v.strip() or None)
    if body.token:
        store.set_setting("netdata_token", body.token.strip())
    poller.reload()
    return {"ok": True}


@app.post("/api/settings/netdata/test")
async def test_netdata():
    nd = NetdataClient(poller.cfg, poller.http)
    if poller.cfg.netdata.mode == "off":
        raise HTTPException(422, "Netdata is turned off.")
    try:
        nodes = await nd.list_nodes() if poller.cfg.netdata.mode == "cloud" else []
    except Exception as e:
        raise HTTPException(502, str(e))
    out = {"ok": True, "nodes": len(nodes), "node_names": [n["name"] for n in nodes][:20], "values": {}, "error": None, "contexts": {}}
    try:
        out["values"] = await nd.snapshot()
    except Exception as e:
        out["ok"], out["error"] = False, str(e)
    if poller.cfg.netdata.mode == "cloud":
        # Show which CPU and network metric names this room really has (Windows agents may differ).
        for key, pattern in (("cpu", "*cpu*"), ("net", "*net*")):
            try:
                out["contexts"][key] = (await nd.list_contexts(pattern))[:40]
            except Exception:
                out["contexts"][key] = []
    return out


@app.get("/api/settings/netdata/nodes")
async def netdata_nodes():
    try:
        return {"nodes": await NetdataClient(poller.cfg, poller.http).list_nodes()}
    except Exception as e:
        raise HTTPException(502, str(e))


@app.put("/api/settings/general")
def put_general(body: GeneralIn):
    store.set_setting("hot_cpu_pct", str(body.hot_cpu_pct))
    poller.reload()
    return {"ok": True}


# ---------- sign in ----------
class LocalLogin(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


def _client_ip(request: Request) -> str:
    """The address of whoever is signing in. The container only listens on 127.0.0.1, so requests come
    through the site's own proxy, which adds the real address as the LAST X-Forwarded-For entry
    (nginx appends to what the client sent; Caddy replaces it). Earlier entries are whatever the
    client typed, so they are never used: trusting them let anyone dodge the sign-in limits."""
    xff = request.headers.get("x-forwarded-for", "")
    last = xff.split(",")[-1].strip() if xff else ""
    if last:
        return last
    return request.client.host if request.client else "?"


# A sign-in PIN can only be finished by the browser that started it.
PIN_COOKIE = "gst_pin"
_pins: dict[str, tuple[int, float]] = {}


@app.post("/api/auth/plex/start")
async def auth_plex_start(request: Request):
    if throttled("plex:" + _client_ip(request), limit=30):
        raise HTTPException(429, "Too many attempts. Wait a few minutes.")
    pin = await PlexAccount(poller.http, client_id()).create_pin()
    now = time.time()
    for k, (_, t) in list(_pins.items()):
        if now - t > 900:
            _pins.pop(k, None)
    nonce = uuid.uuid4().hex
    _pins[nonce] = (int(pin["pin_id"]), now)
    resp = JSONResponse(pin)
    resp.set_cookie(PIN_COOKIE, nonce, max_age=900, httponly=True, samesite="lax", path="/api/auth/",
                    secure=request.url.scheme == "https")
    return resp


@app.get("/api/auth/plex/check/{pin_id}")
async def auth_plex_check(pin_id: int, request: Request):
    bound = _pins.get(request.cookies.get(PIN_COOKIE, ""))
    if not bound or bound[0] != pin_id:
        raise HTTPException(400, "This sign-in expired. Start again.")
    acct = PlexAccount(poller.http, client_id())
    token = await acct.check_pin(pin_id)
    if not token:
        return {"pending": True}
    info = await acct.user_info(token)
    is_admin = is_admin_email(info.get("email"))
    known = directory.get_user(info["id"]) or (directory.find_user_by_email(info["email"]) if info.get("email") else None)
    if not is_admin and not known:
        record_failure("plex:" + _client_ip(request))
        activity.denied(request, "plex", info.get("id"), info.get("username") or info.get("title"), "Plex account not shared on any server")
        raise HTTPException(403, "This Plex account does not have access to any Greystar server. Ask the administrator to share a library with you.")
    if known and known["plex_id"] != info["id"]:
        info["id"] = known["plex_id"]
    directory.upsert_user(info, is_owner=None)
    if is_admin and not store.list_accounts():
        store.save_account(info, token)  # first run: lets Settings find this account's servers
        poller.users_synced_at = 0
        poller.kick()
    user = directory.get_user(info["id"])
    if user and user.get("disabled"):
        activity.denied(request, "plex", info["id"], user.get("title") or user.get("username"), "Access to the dashboard is turned off")
        raise HTTPException(403, "Your access to this dashboard has been turned off.")
    _pins.pop(request.cookies.get(PIN_COOKIE, ""), None)
    session = new_session(directory, "plex", info["id"])
    activity.signed_in(request, "plex", info["id"], (user or {}).get("title") or (user or {}).get("username") or info.get("username"), session, is_admin)
    resp = JSONResponse({"ok": True, "role": "admin" if is_admin else "viewer"})
    set_cookie(resp, request, session)
    resp.delete_cookie(PIN_COOKIE, path="/api/auth/")
    return resp


@app.post("/api/auth/local")
def auth_local(body: LocalLogin, request: Request):
    key = "local:" + _client_ip(request)
    # Also per username, so guesses spread over many addresses still hit a limit.
    ukey = "local-user:" + body.username.strip().lower()
    if throttled(key) or throttled(ukey, limit=20, window=900):
        raise HTTPException(429, "Too many failed sign-ins. Wait a few minutes.")
    a = directory.get_admin(body.username.strip())
    if not a or not check_password(body.password, a["pw_hash"]):
        record_failure(key)
        record_failure(ukey)
        # Only a real admin username is kept: an unknown one may be a password typed in the wrong box.
        activity.denied(request, "local", str(a["id"]) if a else None, a["username"] if a else None, "Wrong username or password")
        raise HTTPException(401, "Wrong username or password.")
    session = new_session(directory, "local", str(a["id"]))
    activity.signed_in(request, "local", str(a["id"]), a["username"], session, True)
    resp = JSONResponse({"ok": True, "role": "admin"})
    set_cookie(resp, request, session)
    return resp


class EmbyLogin(BaseModel):
    username: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=256)


@app.get("/api/auth/options")
def auth_options():
    """Which sign-in buttons the sign-in page shows, and whether it offers Sign up."""
    su = signup.settings()   # the Sign up button shows only when real payments are on (never with Stripe test keys)
    return {"emby": emby.enabled(), "signup": su["enabled"] and su["mode"] == "live" and not signup.problems(su)}


@app.post("/api/auth/emby")
async def auth_emby(body: EmbyLogin, request: Request):
    """Emby members (emby.py): Emby Connect, or a local Emby password. Always a viewer, never an admin."""
    if not emby.enabled():
        raise HTTPException(404, "Emby sign-in is not set up.")
    key = "emby:" + _client_ip(request)
    ukey = "emby-user:" + body.username.strip().lower()
    if throttled(key) or throttled(ukey, limit=20, window=900):
        raise HTTPException(429, "Too many failed sign-ins. Wait a few minutes.")
    try:
        who = await emby.authenticate(body.username, body.password)
    except EmbyError as e:
        if e.status in (401, 403):
            record_failure(key)
            record_failure(ukey)
            activity.denied(request, "emby", None, body.username.strip()[:80], e.message)
        raise HTTPException(e.status, e.message)
    member = emby_member_id(who["emby_id"])
    directory.upsert_emby_user(member, who["emby_id"], who["name"], who["email"])
    user = directory.get_user(member)
    if not user or user.get("disabled"):
        activity.denied(request, "emby", member, who["name"], "Access to the dashboard is turned off")
        raise HTTPException(403, "Your access to this dashboard has been turned off.")
    session = new_session(directory, "emby", member)
    activity.signed_in(request, "emby", member, who["name"], session, False)
    resp = JSONResponse({"ok": True, "role": "viewer"})
    set_cookie(resp, request, session)
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    if request.state.principal is not None:
        activity.record(request, request.state.principal, "logout", "Signed out")
    end_session(directory, request.cookies.get(SESSION_COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/me")
def api_me(request: Request):
    p = me(request)
    return {**p.public(), "actions": p.is_admin and actions_enabled(), "cards_hidden": hidden_cards(p), "globe": globe_settings(p)}


# ---------- stopping a stream (admins; Plex Pass) ----------
def actions_enabled() -> bool:
    """On unless ENABLE_ACTIONS=false in .env."""
    return (env("ENABLE_ACTIONS", "true") or "true").strip().lower() not in ("0", "false", "no", "off")


class StopIn(BaseModel):
    reason: str = Field(default="", max_length=300)


@app.post("/api/streams/{stream_id}/stop")
async def stop_stream(stream_id: str, body: StopIn, request: Request):
    p = admin(request)
    if not actions_enabled():
        raise HTTPException(403, "Stopping streams is turned off (ENABLE_ACTIONS=false).")
    if poller.cfg.use_sample:
        raise HTTPException(409, "These are sample streams. Add a Plex server first.")
    row = next((r for r in poller.streams if r.get("id") == stream_id), None)
    if not row:
        raise HTTPException(404, "That stream has already ended.")
    if not row.get("session_id"):
        raise HTTPException(409, "Plex did not give a session id for this stream, so it cannot be stopped from here.")
    if row.get("source") == "emby" and poller.emby_plays is not None:
        reason = body.reason.strip() or "This stream was stopped by the server admin."
        try:
            await poller.emby_plays.stop(row["session_id"], reason)
        except Exception as e:
            raise HTTPException(502, f"Emby did not stop the stream: {str(e)[:200]}")
        log.info("Stream %s on Emby stopped by %s", stream_id, p.name)
        poller.refresh_now()
        return {"ok": True}
    s = next((x for x in poller.cfg.servers if x.name == row["server"]), None)
    if not s:
        raise HTTPException(404, "That server is no longer set up.")
    reason = body.reason.strip() or "This stream was stopped by the server admin."
    try:
        await poller.client(s).terminate(row["session_id"], reason)
    except Exception as e:
        raise HTTPException(502, f"{s.name} did not stop the stream: {str(e)[:200]}")
    log.info("Stream %s on %s stopped by %s", stream_id, s.name, p.name)
    poller.refresh_now()
    return {"ok": True}


# ---------- playback history and users ----------
def _history_rows(rows: list[dict]) -> list[dict]:
    """History rows for the page. Each play is tied to its server by id, so a play from before a server was
    renamed or re-added still gets its cover and shows the server's current name."""
    by_id = {s.id: s.name for s in poller.cfg.servers}
    by_name = {s.name: s.id for s in poller.cfg.servers}
    out = []
    for r in rows:
        sid = r.get("server_id") or by_name.get(r["server"])
        if sid not in by_id:
            sid = None  # the server was deleted and its history not moved
        out.append({
            "id": r["id"], "server": by_id.get(sid) or r["server"], "watched_on": r["server"], "title": r["title"], "subtitle": r["subtitle"], "kind": r["kind"],
            "device": r["device"], "player": r["player"], "location": r["location"], "method": r["method"],
            "resolution": r["resolution"], "started_at": r["started_at"], "stopped_at": r["stopped_at"],
            "user": r.get("username"), "user_id": r.get("user_id"),
            "watched_min": round((r["watched_sec"] or 0) / 60), "progress_pct": r["progress_pct"], "source": r["source"],
            "live": r["stopped_at"] is None,
            "poster": (f"/api/emby/poster/{r['art']}" if r["server"] == EMBY_SERVER and r["art"] else
                       f"/api/poster/{sid}/{r['rating_key']}" if sid and r["rating_key"] and r["art"] else None),
        })
    return out


def _user_public(u: dict, with_email: bool = True) -> dict:
    return {
        "id": u["plex_id"], "username": u.get("username"), "name": u.get("title") or u.get("username"),
        "email": u.get("email") if with_email else None, "thumb": u.get("thumb"), "shared": bool(u.get("shared")),
        "owner": bool(u.get("is_owner")), "disabled": bool(u.get("disabled")), "last_seen": u.get("last_seen"),
        "last_login": u.get("last_login"), "custom_sections": json.loads(u["sections"]) if u.get("sections") else None,
        "sections": user_sections(store, u), "admin": u.get("source") != "emby" and is_admin_email(u.get("email")),
        "servers": json.loads(u["servers"]) if u.get("servers") else [], "emby": u.get("source") == "emby",
    }


@app.get("/api/me/history")
def api_my_history(request: Request, before: int | None = None, limit: int = 50):
    p = need(request, "history")
    if not p.member:
        return {"user": {"name": p.name}, "stats": None, "rows": []}
    u = directory.get_user(p.subject)
    return {"user": _user_public(u, with_email=True), "stats": directory.user_stats(p.subject),
            "rows": _history_rows(directory.history(p.subject, before, limit))}


@app.get("/api/titles/history")
def api_title_history(request: Request, title: str = Query(min_length=1, max_length=300), kind: str | None = Query(None, max_length=20),
                      year: str | None = Query(None, max_length=8), episode: str | None = Query(None, max_length=300),
                      before: int | None = None, limit: int = 50):
    """Every play of one show or movie, on all servers (the title on a stream card opens this). Administrators see
    everyone's plays; a member sees only their own."""
    p = me(request)
    if p.is_admin:
        who = None
    elif p.member and (p.can("history") or p.can("mystreams") or p.can("streams")):
        who = str(p.subject)
    else:
        raise HTTPException(403, "You do not have access to this section.")
    rows = _history_rows(directory.title_history(title, kind, year, episode, who, before, limit))
    if who is not None:
        for r in rows:
            r.pop("user_id", None)
    return {"title": title, "kind": kind, "episode": episode, "scope": "you" if who is not None else "everyone",
            "stats": directory.title_stats(title, kind, year, episode, who) if before is None else None, "rows": rows}


RECAP_DAYS = {"week": 7, "month": None, "year": None}


def _period_bounds(period: str, tz_min: int, now: float | None = None) -> tuple[int, int, int, int, str]:
    """(start, end, previous start, previous end, label) in UTC seconds for this week (last 7 days), this
    calendar month or this calendar year, in the viewer's local time (tz_min = minutes east of UTC)."""
    off = dt.timedelta(minutes=tz_min)
    local_now = dt.datetime.fromtimestamp(now or time.time(), dt.timezone.utc) + off
    end = int((local_now - off).timestamp())
    if period == "week":
        start_l = (local_now - dt.timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
        prev_l = start_l - dt.timedelta(days=7)
        label = "Last 7 days"
    elif period == "year":
        start_l = local_now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        prev_l = start_l.replace(year=start_l.year - 1)
        label = str(local_now.year)
    else:
        start_l = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        prev_l = (start_l - dt.timedelta(days=1)).replace(day=1)
        label = local_now.strftime("%B")
    to_utc = lambda d: int((d - off).replace(tzinfo=dt.timezone.utc).timestamp()) if d.tzinfo is None else int((d - off).timestamp())
    start = to_utc(start_l)
    prev_start = to_utc(prev_l)
    prev_end = prev_start + (end - start)  # the same stretch of the period before, so the numbers compare fairly
    return start, end, prev_start, prev_end, label


def recap_for(plex_id: str, period: str, tz_min: int, now: float | None = None) -> dict:
    start, end, pstart, pend, label = _period_bounds(period, tz_min, now)
    off = tz_min * 60
    rows = [dict(r) for r in store.db.execute(
        "SELECT id, server, server_id, rating_key, title, subtitle, kind, started_at, last_seen, watched_sec, progress_pct, duration_min, art, "
        "username, device, player, platform, location, method, resolution, stopped_at, source "
        "FROM plays WHERE user_id = ? AND started_at >= ? AND started_at < ? ORDER BY started_at DESC", (str(plex_id), start, end))]
    prev_sec = store.db.execute("SELECT COALESCE(SUM(watched_sec), 0) AS s FROM plays WHERE user_id = ? AND started_at >= ? AND started_at < ?",
                                (str(plex_id), pstart, pend)).fetchone()["s"]
    secs = sum(int(r["watched_sec"] or 0) for r in rows)
    episodes = sum(1 for r in rows if r["kind"] == "Episode")
    movies = sum(1 for r in rows if r["kind"] == "Movie")
    # Longest run of days in a row with something watched (local days).
    days = sorted({(r["started_at"] + off) // 86400 for r in rows})
    best = run = 0
    best_end = None
    for i, d in enumerate(days):
        run = run + 1 if i and d == days[i - 1] + 1 else 1
        if run > best:
            best, best_end = run, d
    streak = {"days": best, "from": dt.date.fromordinal(dt.date(1970, 1, 1).toordinal() + best_end - best + 1).isoformat() if best else None,
              "to": dt.date.fromordinal(dt.date(1970, 1, 1).toordinal() + best_end).isoformat() if best else None}
    # When: watched time by local weekday and hour (plays without a measured time count 30 minutes).
    by_hour = [0] * 24
    by_slot: dict[tuple[int, int], int] = {}
    for r in rows:
        w = int(r["watched_sec"] or 0) or 1800
        local = dt.datetime.fromtimestamp(r["started_at"] + off, dt.timezone.utc)
        by_hour[local.hour] += w
        by_slot[(local.weekday(), local.hour)] = by_slot.get((local.weekday(), local.hour), 0) + w
    prime = max(by_slot.items(), key=lambda kv: kv[1])[0] if by_slot else None
    # Most watched titles (shows grouped by show).
    tops: dict[str, dict] = {}
    for r in rows:
        t = tops.setdefault(r["title"] or "Unknown", {"title": r["title"] or "Unknown", "kind": r["kind"], "plays": 0, "sec": 0, "row": r})
        t["plays"] += 1
        t["sec"] += int(r["watched_sec"] or 0)
    top = sorted(tops.values(), key=lambda t: (t["sec"], t["plays"]), reverse=True)[:5]
    top_rows = _history_rows([t["row"] for t in top])
    return {
        "period": period, "label": label, "start": start, "end": end,
        "hours": round(secs / 3600, 1), "prev_hours": round(prev_sec / 3600, 1),
        "plays": len(rows), "episodes": episodes, "movies": movies, "streak": streak,
        "prime": {"weekday": prime[0], "hour": prime[1]} if prime else None,
        "by_hour": [round(x / 3600, 2) for x in by_hour],
        "top": [{"title": t["title"], "kind": t["kind"], "plays": t["plays"], "hours": round(t["sec"] / 3600, 1), "poster": tr.get("poster")}
                for t, tr in zip(top, top_rows)],
        "last": _history_rows(rows[:1])[0] if rows else None,
    }


@app.get("/api/me/recap")
def api_my_recap(request: Request, period: str = "month", tz: int = 0):
    """This person's own viewing for the week, month or year (My month home layout). tz: minutes east of UTC."""
    p = need(request, "history")
    if not p.member:
        return {"period": period, "plays": 0}
    if period not in ("week", "month", "year"):
        raise HTTPException(400, "period is week, month or year.")
    return recap_for(str(p.subject), period, max(-840, min(840, tz)))


@app.get("/api/users")
def api_users(request: Request, q: str = "", server: str = "", limit: int = 50):
    """Search people by username, display name or email. server: only people on that server."""
    admin(request)
    rows = directory.search_users(q[:100], max(1, min(limit, 5000)) if not server else 5000)
    billing = poller.billing.status_map()
    manual = poller.billing.manual_paid_map()
    out = [{**_user_public(u), "plays": u["plays"], "plays_30d": u["plays_30d"], "last_play": u["last_play"],
            "billing_status": billing.get(u["plex_id"], "none"),
            "manual_paid_until": (manual.get(u["plex_id"]) or {}).get("until")} for u in rows]
    if server:
        out = [u for u in out if server in u["servers"]][: max(1, min(limit, 5000))]
    return {"rows": out, "servers": [s.name for s in poller.cfg.servers]}


@app.get("/api/users/{plex_id}")
def api_user(request: Request, plex_id: str):
    admin(request)
    u = directory.get_user(plex_id)
    if not u:
        raise HTTPException(404, "No such user.")
    return {"user": _user_public(u), "stats": directory.user_stats(plex_id), "billing": poller.billing.summary(plex_id)}


@app.get("/api/users/{plex_id}/profile")
def api_user_profile(request: Request, plex_id: str, tz: int = 0):
    """Users page (admins): everything about one person in one go. Who they are, their Stripe subscription and
    recent charges, their viewing (totals, hours per day for 30 days, top titles, devices), what they requested
    and what they did on this site. Play history itself pages through /api/users/{id}/history."""
    admin(request)
    u = directory.get_user(plex_id)
    if not u:
        raise HTTPException(404, "No such user.")
    reqs, n_reqs = directory.user_requests(plex_id, 20)
    acts, n_acts = directory.user_activity(plex_id, 30)
    return {
        "user": {**_user_public(u), "first_seen": u.get("first_seen")},
        "billing": poller.billing.summary(plex_id),
        "charges": poller.billing.charges(plex_id, 12),
        "watch": directory.watch_profile(plex_id, max(-840, min(840, tz))),
        "requests": [{**r, "is4k": bool(r["is4k"]), "seasons": [int(x) for x in (r["seasons"] or "").split(",") if x.strip().isdigit()],
                      "poster": (IMAGES + "w154" + r["poster"]) if r["poster"] and str(r["poster"]).startswith("/") else None} for r in reqs],
        "requests_total": n_reqs,
        "activity": acts, "activity_total": n_acts,
    }


@app.get("/api/users/{plex_id}/history")
def api_user_history(request: Request, plex_id: str, before: int | None = None, limit: int = 50):
    admin(request)
    if not directory.get_user(plex_id):
        raise HTTPException(404, "No such user.")
    return {"rows": _history_rows(directory.history(plex_id, before, limit))}


# ---------- marked as paid by hand (free month) ----------
class ManualPaidIn(BaseModel):
    until: int = Field(gt=0)                      # paid up to this moment (unix seconds)
    note: str = Field("", max_length=200)


@app.post("/api/users/{plex_id}/manual-paid")
def api_set_manual_paid(request: Request, plex_id: str, body: ManualPaidIn):
    """Mark this person as paid up to a date by hand: a free month, or a payment taken outside Stripe.

    Until that moment nothing treats them as behind: no "your payment did not go through" notice, and the
    access-hold watcher (stripe_plex_entitlement.py, which reads this straight from the database) skips them,
    so their libraries are never pulled for that period.
    """
    p = admin(request)
    if not directory.get_user(plex_id):
        raise HTTPException(404, "No such user.")
    now = int(time.time())
    if body.until <= now:
        raise HTTPException(422, "Pick a date in the future.")
    if body.until > now + MANUAL_PAID_MAX_DAYS * 86400:
        raise HTTPException(422, f"That is more than {MANUAL_PAID_MAX_DAYS} days away. Mark a shorter period as paid.")
    poller.billing.set_manual_paid(plex_id, body.until, body.note, p.email or p.name)
    # Take back the "your payment did not go through" notice straight away, so they stop seeing it.
    notifier.withdraw(f"plex:{plex_id}", "billing:payment")
    return {"ok": True, "billing": poller.billing.summary(plex_id)}


@app.delete("/api/users/{plex_id}/manual-paid")
def api_clear_manual_paid(request: Request, plex_id: str):
    """Undo it: payment checks and access holds apply to this person again from now on."""
    admin(request)
    if not directory.get_user(plex_id):
        raise HTTPException(404, "No such user.")
    poller.billing.clear_manual_paid(plex_id)
    return {"ok": True, "billing": poller.billing.summary(plex_id)}


@app.get("/api/me/servers")
def api_my_servers(request: Request):
    """The servers this person is on (shared with them or streamed from), each with Online or Offline and since
    when. Nothing else about the servers: no addresses, errors or load. Admins get every server."""
    p = me(request)
    servers = [s for s in poller.cfg.servers if s.enabled]
    if not p.is_admin:
        u = directory.get_user(p.subject) or {}
        names = set(json.loads(u.get("servers") or "[]"))
        alias = {a["old_name"]: a["server_id"] for a in store.aliases()}
        ids = {s.id for s in servers if s.name in names} | {alias[n] for n in names if n in alias}
        servers = [s for s in servers if s.id in ids]
    out = []
    for s in servers:
        h = poller.health_of(s.id)   # the same record the Servers card and the notifier read (pick O3A)
        out.append({"id": s.id, "name": s.name, "online": h["online"] if h["since"] is not None else None, "since": h["since"]})
    return {"servers": out, "now": int(time.time())}


@app.get("/api/me/subscription")
def api_my_subscription(request: Request):
    """The signed-in person's own Stripe subscription. Everyone may see their own."""
    p = me(request)
    if not p.member:
        return {"status": "none", "subscriptions": [], "last_payment": None, "configured": bool(store.get_setting("stripe_key"))}
    return {**poller.billing.summary(p.subject), "configured": bool(store.get_setting("stripe_key"))}


# ---------- settings: billing (Stripe; PayPal later) ----------
class StripeKeyIn(BaseModel):
    key: str = Field(min_length=10, max_length=300)


class BillingLinkIn(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    plex_id: str = Field(min_length=1, max_length=64)


def full_stripe_key() -> bool:
    """True when the saved key is Stripe's full secret key (sk_), which can change anything in the account, instead
    of a restricted read-only one (rk_). Accepted, with a red warning in Settings (Glenn's pick 5B, Nov 15 2026)."""
    return (store.get_setting("stripe_key") or "").startswith("sk_")


@app.get("/api/settings/billing")
def get_billing():
    return {"has_key": bool(store.get_setting("stripe_key")), "full_key": full_stripe_key(), "synced_at": poller.billing_synced_at or None,
            "error": poller.billing_error, "counts": poller.billing.counts(), "links": poller.billing.links()}


@app.put("/api/settings/billing")
async def put_billing(body: StripeKeyIn):
    key = body.key.strip()
    if not key.startswith(("rk_", "sk_")):
        raise HTTPException(422, "That does not look like a Stripe key. Use a restricted key (rk_live_...).")
    check = await StripeClient(key, poller.http).check()
    missing = [k for k, v in check.items() if v is not True]
    if "customers" in missing:
        raise HTTPException(422, f"Stripe refused the key: {check['customers']}")
    store.set_setting("stripe_key", key)
    poller.billing_synced_at = 0  # sync right away
    poller.kick()
    return {"ok": True, "missing": missing, "full_key": key.startswith("sk_")}


@app.delete("/api/settings/billing")
def delete_billing():
    store.set_setting("stripe_key", None)
    return {"ok": True}


@app.post("/api/settings/billing/sync")
async def sync_billing():
    if not store.get_setting("stripe_key"):
        raise HTTPException(409, "Add a Stripe key first.")
    try:
        counts = await poller.sync_billing()
    except Exception as e:
        raise HTTPException(502, f"Stripe sync failed: {e}")
    return {"ok": True, **counts, **poller.billing.counts()}


@app.get("/api/settings/billing/unmatched")
def billing_unmatched(q: str = "", limit: int = 100):
    return {"rows": poller.billing.unmatched(q[:100], max(1, min(limit, 500)))}


@app.post("/api/settings/billing/links")
def billing_link(body: BillingLinkIn):
    if not directory.get_user(body.plex_id):
        raise HTTPException(404, "No such Plex user.")
    poller.billing.link(body.email, body.plex_id)
    return {"ok": True, "summary": poller.billing.summary(body.plex_id)}


@app.delete("/api/settings/billing/links/{email}")
def billing_unlink(email: str):
    poller.billing.unlink(email)
    return {"ok": True}


# ---------- settings: access, admins, users, history import ----------
class DefaultsIn(BaseModel):
    sections: list[str]


class UserAccessIn(BaseModel):
    sections: list[str] | None = None
    use_defaults: bool = False
    disabled: bool | None = None


class AdminIn(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")
    password: str = Field(min_length=1, max_length=256)


class PasswordIn(BaseModel):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=1, max_length=256)


@app.get("/api/settings/access")
def get_access(request: Request):
    p = admin(request)
    return {"sections": SECTIONS, "default_sections": default_sections(store), "admin_plex_email": admin_plex_email(),
            "admins": directory.list_admins(), "me": p.public()}


@app.put("/api/settings/access/defaults")
def put_defaults(body: DefaultsIn):
    store.set_setting("default_sections", json.dumps([s for s in body.sections if s in SECTION_KEYS]))
    return {"ok": True}


@app.put("/api/settings/users/{plex_id}")
def put_user_access(plex_id: str, body: UserAccessIn):
    u = directory.get_user(plex_id)
    if not u:
        raise HTTPException(404, "No such user.")
    if body.disabled and is_admin_email(u.get("email")):
        raise HTTPException(409, "The administrator Plex account cannot be turned off.")
    sections = [s for s in body.sections if s in SECTION_KEYS] if body.sections is not None else None
    directory.set_user_access(plex_id, sections=sections, use_defaults=body.use_defaults, disabled=body.disabled)
    return {"ok": True}


@app.post("/api/settings/admins")
def add_admin(body: AdminIn):
    problem = password_problem(body.password)
    if problem:
        raise HTTPException(422, problem)
    try:
        aid = directory.add_admin(body.username, hash_password(body.password))
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"An admin login named {body.username} already exists.")
    return {"id": aid}


@app.delete("/api/settings/admins/{admin_id}")
def delete_admin(admin_id: int, request: Request):
    p = admin(request)
    if p.kind == "local" and p.subject == str(admin_id):
        raise HTTPException(409, "You cannot delete the login you are using.")
    if not directory.get_admin_by_id(admin_id):
        raise HTTPException(404)
    if len(directory.list_admins()) == 1 and not admin_plex_email():
        raise HTTPException(409, "This is the only way to administer the dashboard. Set ADMIN_PLEX_EMAIL or add another admin first.")
    directory.delete_admin(admin_id)
    return {"ok": True}


@app.put("/api/settings/admins/me/password")
def change_password(body: PasswordIn, request: Request):
    p = admin(request)
    if p.kind != "local":
        raise HTTPException(409, "Your Plex account's password is managed by Plex.")
    a = directory.get_admin_by_id(int(p.subject))
    pkey = "pwchange:" + str(p.subject)
    if throttled(pkey, limit=5, window=900):
        raise HTTPException(429, "Too many wrong passwords. Wait a few minutes.")
    if not a or not check_password(body.current, a["pw_hash"]):
        record_failure(pkey)
        raise HTTPException(401, "Current password is wrong.")
    problem = password_problem(body.new)
    if problem:
        raise HTTPException(422, problem)
    directory.set_admin_password(a["id"], hash_password(body.new))
    session = new_session(directory, "local", str(a["id"]))
    resp = JSONResponse({"ok": True})
    set_cookie(resp, request, session)
    return resp


@app.post("/api/settings/users/sync")
async def sync_users():
    try:
        n = await poller.sync_users()
    except Exception as e:
        raise HTTPException(502, f"Could not load users from plex.tv: {e}")
    if poller.users_sync_error:
        raise HTTPException(409, poller.users_sync_error)
    return {"ok": True, "users": n}


@app.post("/api/settings/history/import")
async def import_history():
    if poller.cfg.use_sample:
        raise HTTPException(409, "Add a Plex server first.")
    try:
        await poller.sync_users()
    except Exception:
        pass
    r = await poller.import_history()
    if poller.emby_plays is not None:  # Emby's activity log too (emby_plays.py)
        try:
            e = await poller.emby_plays.import_history()
            r = {**r, "added": r.get("added", 0) + e["added"], "already_had": r.get("already_had", 0) + e["skipped"]}
        except Exception as x:  # noqa: BLE001
            r = {**r, "errors": list(r.get("errors") or []) + [f"Emby: {x}"]}
    store.set_setting("history_imported_at", str(int(time.time())))
    return r



# ---------- Requests (Seerr) ----------
class SeerrIn(BaseModel):
    url: str = Field(min_length=8, max_length=300)
    key: str | None = Field(default=None, max_length=300)


@app.get("/api/settings/requests")
async def get_requests_settings():
    return {"url": store.get_setting("seerr_url"), "has_key": bool(store.get_setting("seerr_key")),
            "error": seerr.last_error, "links": len(seerr.links())}


@app.put("/api/settings/requests")
async def put_requests_settings(body: SeerrIn):
    url = body.url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(422, "Use the full address, for example https://requests.example.com")
    old_url, old_key = store.get_setting("seerr_url"), store.get_setting("seerr_key")
    store.set_setting("seerr_url", url)
    if body.key:
        store.set_setting("seerr_key", body.key.strip())
    seerr.clear_cache()
    try:
        info = await seerr.test()
    except SeerrError as e:
        store.set_setting("seerr_url", old_url)  # keep the working connection
        store.set_setting("seerr_key", old_key)
        raise HTTPException(422, "Seerr did not accept that: " + e.message)
    seerr.last_error = None
    return {"ok": True, **info}


@app.post("/api/settings/requests/test")
async def test_requests_settings():
    try:
        info = await seerr.test()
    except SeerrError as e:
        seerr.last_error = e.message
        raise HTTPException(e.status if 400 <= e.status < 600 else 502, e.message)
    seerr.last_error = None
    return {"ok": True, **info, "links": len(seerr.links())}


@app.delete("/api/settings/requests")
def delete_requests_settings():
    store.set_setting("seerr_key", None)
    seerr.clear_cache()
    return {"ok": True}


@app.get("/api/settings/requests/links")
def requests_links():
    out = []
    for l in seerr.links():
        u = directory.get_user(l["plex_id"]) or {}
        out.append({**l, "name": u.get("title") or u.get("username") or l["plex_id"], "username": u.get("username")})
    return {"rows": out}


@app.delete("/api/settings/requests/links/{plex_id}")
def requests_unlink(plex_id: str):
    seerr.drop_link(plex_id)
    return {"ok": True}


# ---------- activity log (admins only; app/activity.py) ----------
class PageIn(BaseModel):
    path: str = Field(max_length=300)
    title: str | None = Field(default=None, max_length=300)


@app.post("/api/activity/page")
def api_activity_page(body: PageIn, request: Request):
    """The page says which page it opened (the server cannot see the part of the address after #)."""
    p = me(request)
    return {"ok": activity.page(request, p, body.path, body.title)}


@app.get("/api/settings/activity")
def api_activity(request: Request, q: str = "", who: str | None = None, before: int | None = None, limit: int = 20):
    admin(request)
    return activity.visits(q[:80], who, before, limit)


@app.get("/api/settings/activity/summary")
def api_activity_summary(request: Request, q: str = "", who: str | None = None, tz: int = 0):
    """tz: the admin's offset from UTC in minutes (JavaScript's -getTimezoneOffset())."""
    admin(request)
    return activity.summary(q[:80], who, max(-840, min(840, tz)))


@app.get("/api/settings/activity/people")
def api_activity_people(request: Request, q: str = ""):
    admin(request)
    return {"people": activity.people(q[:80])}


@app.get("/api/settings/requests/log")
async def requests_log(q: str = "", kind: str = "", group: str = "all", page: int = 1, size: int = 50):
    """Every request made through this site: who, what, when, and where it stands now. Movies and series (Seerr),
    and comics, ebooks and audiobooks (the media site)."""
    errors: dict = {}
    rows, error = await request_log.build(seerr, directory, media, errors, status=status)
    flags = seerr.help.flags([r["request"] for r in rows if r.get("request")])
    for r in rows:  # the one retry and Notify admin (app/request_help.py)
        f = flags.get(r.get("request") or 0) or {}
        r["help"] = "notified" if f.get("notified_at") and not f.get("handled_at") else "retried" if f.get("retried_at") else None
    base = [r for r in rows if request_log.matches(r, q.strip(), kind, "all")]
    hit = [r for r in base if request_log.matches(r, "", "", group)]
    return {**request_log.page_of(hit, page, max(10, min(size, 200))), "counts": request_log.counts(base), "error": error,
            "totals": request_log.totals(rows, time.time()), "connected": seerr.configured(), "image_base": IMAGES + "w92",
            "books": bool(media.enabled()), "media_error": errors.get("media"), "groups": LOG_GROUPS}


@app.get("/api/settings/requests/log/cover/{kind}/{item_id}")
async def requests_log_cover(kind: str, item_id: int):
    """A comic, ebook or audiobook request's cover for the Request log (admins; from the media site, served from here)."""
    if kind not in request_log.BOOK_KINDS or item_id < 1 or not media.enabled():
        raise HTTPException(404, "No cover.")
    body = await media.cover(kind, item_id)
    if not body:
        raise HTTPException(404, "No cover.")
    return Response(content=body, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/settings/requests/log.csv")
async def requests_log_csv(q: str = "", kind: str = "", group: str = "all", tz: int = 0):
    rows, _ = await request_log.build(seerr, directory, media, status=status)
    rows = [r for r in rows if request_log.matches(r, q.strip(), kind, group)]
    tzinfo = dt.timezone(dt.timedelta(minutes=max(-14 * 60, min(14 * 60, tz))))
    name = "requests-" + dt.datetime.now(tzinfo).strftime("%Y-%m-%d") + ".csv"
    return Response(request_log.to_csv(rows, tzinfo), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.post("/api/settings/requests/log/import")
async def requests_log_import():
    try:
        return await request_log.import_earlier(seerr, directory, seerr.title_of)
    except SeerrError as e:
        raise HTTPException(e.status if 400 <= e.status < 600 else 502, e.message)


@app.get("/api/settings/requests/help")
def requests_help():
    """Failed requests a person tried again once and then asked the admin to look at (Notify admin)."""
    out = []
    for f in seerr.help.needs_you():
        u = directory.get_user(f["subject"]) or {}
        out.append({"request": f["request_id"], "kind": f["kind"], "tmdb": f["tmdb_id"], "title": f["title"] or "Unknown title",
                    "who": u.get("title") or u.get("username") or f["subject"], "notified_at": f["notified_at"],
                    # a negative id is a show that could not be requested automatically (RequestHelp.ask_to_add)
                    "why": "add" if int(f["request_id"]) < 0 else "failed"})
    return {"count": len(out), "rows": out}


@app.post("/api/settings/requests/help/{request_id}/handled")
def requests_help_handled(request_id: int):
    seerr.help.mark_handled(request_id)
    return {"ok": True, "count": seerr.help.needs_count()}


@app.get("/api/settings/requests/misses")
def requests_misses(days: int = 7):
    """Movie and show searches that found nothing: the words and how often, never who searched."""
    d = 30 if days == 30 else 7
    return {"days": d, "rows": seerr.help.misses(d)}


# ---------- Books & comics (the Greystar media site in a frame) ----------
@app.get("/api/books/config")
def books_config(request: Request):
    p = need(request, "books")
    return {"enabled": media.enabled(), "origin": media.url() if media.enabled() else None,
            "plex": p.member}  # a member sign-in (Plex or Emby) the media site can know


@app.get("/api/books/link")
def books_link(request: Request, next: str = "/"):
    """A fresh sign-in address for the frame. Each one works once, for 60 seconds."""
    p = need(request, "books")
    if not media.enabled():
        raise HTTPException(409, "Books & comics is not set up yet.")
    if not p.member:
        raise HTTPException(409, "Books & comics signs you in with your Plex or Emby account. Sign in to this site with Plex or Emby to use it.")
    user = directory.get_user(p.subject)
    if not user:
        raise HTTPException(404, "Your account is not known here yet. Sign out and sign in again.")
    return {"url": media.sign_in_url(user, next), "origin": media.url()}


class MediaIn(BaseModel):
    url: str | None = Field(default=None, max_length=300)
    secret: str | None = Field(default=None, max_length=300)
    enabled: bool | None = None


@app.get("/api/settings/books")
def get_books_settings():
    return media.settings()


@app.put("/api/settings/books")
def put_books_settings(body: MediaIn):
    try:
        return media.save(body.url, body.secret, body.enabled)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.delete("/api/settings/books")
def delete_books_settings():
    media.forget_secret()
    return media.settings()


# ---------- Radarr & Sonarr (download progress, Unwatched cleanup) ----------
class ArrIn(BaseModel):
    url: str = Field(default="", max_length=300)
    key: str | None = Field(default=None, max_length=200)


ARR_SLOTS = ("radarr", "sonarr", "radarr4k", "sonarr4k")


@app.get("/api/settings/arr")
def get_arr_settings():
    return arr.settings()


@app.put("/api/settings/arr/{slot}")
async def put_arr_settings(slot: str, body: ArrIn):
    if slot not in ARR_SLOTS:
        raise HTTPException(404, "No such connection.")
    old_url, old_key = store.get_setting(slot + "_url"), store.get_setting(slot + "_key")
    try:
        arr.save(slot, body.url, body.key)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if not body.url.strip():
        return {"ok": True, "removed": True}
    if not store.get_setting(slot + "_key"):
        raise HTTPException(422, "Add the API key too (Settings, General in Radarr or Sonarr).")
    try:
        return {"ok": True, **(await arr.test(slot))}
    except ArrError as e:
        store.set_setting(slot + "_url", old_url)  # keep the working connection
        store.set_setting(slot + "_key", old_key)
        raise HTTPException(422, "That did not work: " + e.message)


@app.post("/api/settings/arr/{slot}/test")
async def test_arr_settings(slot: str):
    if slot not in ARR_SLOTS:
        raise HTTPException(404, "No such connection.")
    try:
        return {"ok": True, **(await arr.test(slot))}
    except ArrError as e:
        arr.last_error[slot] = e.message
        raise HTTPException(e.status if 400 <= e.status < 600 else 502, e.message)


@app.delete("/api/settings/arr/{slot}")
def delete_arr_settings(slot: str):
    if slot not in ARR_SLOTS:
        raise HTTPException(404, "No such connection.")
    arr.save(slot, "", None)
    return {"ok": True}


@app.post("/api/settings/arr/from-seerr")
async def arr_from_seerr():
    """Fill in Radarr and Sonarr from Seerr's own settings (its default servers), then test each."""
    try:
        done = await arr.from_seerr(seerr)
    except SeerrError as e:
        raise HTTPException(e.status if 400 <= e.status < 600 else 502, "Seerr: " + e.message)
    if not done:
        raise HTTPException(409, "Seerr has no Radarr or Sonarr servers set up.")
    return {"ok": True, "found": done}


# ---------- Unwatched cleanup (admins; the board is Glenn's pick B) ----------
class CleanupIn(BaseModel):
    mode: str | None = Field(default=None, pattern="^(off|review|auto)$")
    days: int | None = Field(default=None, ge=1, le=90)
    hour: int | None = Field(default=None, ge=0, le=23)


class KeepIn(BaseModel):
    note: str | None = Field(default=None, max_length=200)


class ExtendIn(BaseModel):
    days: int = Field(default=7, ge=1, le=60)


@app.get("/api/settings/cleanup")
async def get_cleanup(fresh: bool = True):
    if fresh and cleanup.enabled():
        try:
            async with cleanup._busy:
                await asyncio.wait_for(cleanup.refresh(), timeout=20)
        except asyncio.TimeoutError:
            pass
    return cleanup.board()


@app.get("/api/settings/cleanup/count")
def cleanup_count():
    return {"due": cleanup.due_count() if cleanup.enabled() else 0, "mode": cleanup.mode()}


@app.put("/api/settings/cleanup")
def put_cleanup(body: CleanupIn):
    if body.mode:
        cleanup.set_mode(body.mode)
    if body.days:
        store.set_setting("cleanup_days", str(body.days))
    if body.hour is not None:
        store.set_setting("cleanup_hour", str(body.hour))
    return cleanup.settings()


def _cleanup_item(item_id: int):
    try:
        return cleanup._get(item_id)
    except KeyError:
        raise HTTPException(404, "That title is not being tracked.") from None


@app.post("/api/settings/cleanup/{item_id}/keep")
def cleanup_keep(item_id: int, body: KeepIn, request: Request):
    _cleanup_item(item_id)
    cleanup.keep(item_id, me(request).name, body.note)
    return {"ok": True}


@app.post("/api/settings/cleanup/{item_id}/extend")
def cleanup_extend(item_id: int, body: ExtendIn):
    _cleanup_item(item_id)
    try:
        cleanup.extend(item_id, body.days)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/api/settings/cleanup/{item_id}/track")
def cleanup_track(item_id: int):
    _cleanup_item(item_id)
    try:
        cleanup.track_again(item_id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/api/settings/cleanup/{item_id}/delete")
async def cleanup_delete(item_id: int, request: Request):
    _cleanup_item(item_id)
    res = await cleanup.delete(item_id, me(request).name)
    if not res.get("ok"):
        raise HTTPException(502, res.get("error") or "It could not be removed.")
    return res


app.include_router(make_router(seerr, directory, need, media, cleanup, arr, onplex, status))
app.include_router(notify_router(notifier, me, lambda: poller.cfg.use_sample))
app.include_router(signup_router(
    signup, admin, lambda request: _client_ip(request),
    on_member=lambda request, row, session: activity.signed_in(request, "plex", row["plex_id"], row.get("title") or row.get("username"), session, False),
    on_change=lambda request, label: activity.record(request, request.state.principal, "change", label)))
app.include_router(referrals_router(referrals, me, admin,
                                    on_change=lambda request, label: activity.record(request, request.state.principal, "change", label)))


# ---------- phone and computer alerts (Web Push, app/push.py; web/push.js and web/sw.js) ----------
class PushSubIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)
    p256dh: str = Field(min_length=20, max_length=200)
    auth: str = Field(min_length=10, max_length=100)
    device: str | None = Field(default=None, max_length=200)
    silent: bool = False   # background keepalive (push.js, re-tells us on each visit): not a user action, don't log it


class PushOffIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)


class PushChoicesIn(BaseModel):
    choices: dict[str, bool]


def _push_who(p: Principal) -> str:
    return f"{p.kind}:{p.subject}"


@app.get("/api/push")
def push_config(request: Request, endpoint: str = ""):
    """The key the browser subscribes with, this person's devices and what they get. endpoint: is this device on."""
    p = me(request)
    devs = push.devices(p.kind, p.subject)
    return {"publicKey": push.public_key(), "choices": push.choices(_push_who(p), p.is_admin),
            "labels": [{"key": c["key"], "label": c["label"]} for c in PUSH_CHOICES if p.is_admin or not c.get("admin")],
            "devices": [{"id": d["id"], "device": d["device"], "created": d["created"], "last_ok": d["last_ok"],
                         "this": bool(endpoint) and d["endpoint"] == endpoint} for d in devs],
            "thisDevice": bool(endpoint) and any(d["endpoint"] == endpoint for d in devs)}


@app.post("/api/push/subscribe")
def push_subscribe(body: PushSubIn, request: Request):
    p = me(request)
    try:
        push.subscribe(p.kind, p.subject, body.endpoint, body.p256dh, body.auth, body.device)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not body.silent:
        activity.record(request, p, "change", "Turned on phone & computer alerts", body.device)
    return {"ok": True}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(body: PushOffIn, request: Request):
    p = me(request)
    return {"ok": push.unsubscribe(p.kind, p.subject, body.endpoint)}


@app.delete("/api/push/devices/{dev_id}")
def push_forget(dev_id: int, request: Request):
    p = me(request)
    d = next((x for x in push.devices(p.kind, p.subject) if x["id"] == dev_id), None)
    if not d:
        raise HTTPException(404, "That device is not on your list.")
    return {"ok": push.unsubscribe(p.kind, p.subject, d["endpoint"])}


@app.put("/api/push/choices")
def push_choices(body: PushChoicesIn, request: Request):
    p = me(request)
    push.set_choices(_push_who(p), body.choices)
    return {"choices": push.choices(_push_who(p), p.is_admin)}


@app.post("/api/push/test")
async def push_test(request: Request):
    """A test alert to every device this person turned on. Says how each one went."""
    p = me(request)
    if throttled("push-test:" + _push_who(p), limit=6, window=300):
        raise HTTPException(429, "Wait a few minutes before sending another test.")
    record_failure("push-test:" + _push_who(p))   # counts every test, so the limit is 6 per 5 minutes
    devs = [dict(r) for r in store.db.execute("SELECT * FROM push_subs WHERE who_kind = ? AND who_id = ?", (p.kind, str(p.subject)))]
    if not devs:
        raise HTTPException(409, "Turn alerts on for this device first.")
    msg = {"title": "Greystar test alert", "body": "Alerts are working on this device.", "url": "/", "tag": "push-test", "kind": "test"}
    out = []
    for d in devs:
        st = await push.send(d, msg)
        out.append({"device": d["device"], "ok": 200 <= st < 300, "status": st})
    return {"results": out}


@app.get("/sw.js")
def service_worker():
    """The alerts service worker. Served from the root so it covers the whole site; never cached, so updates land."""
    return FileResponse(Path(WEB_DIR) / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


# ---------- static dashboard ----------
if Path(WEB_DIR).exists():
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
