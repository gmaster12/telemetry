"""Users page: one person's profile (billing, viewing, requests, site activity) is admin-only and adds up."""
import sys
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture()
def M(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("ADMIN_PLEX_EMAIL", "cluster@mail.com")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("WEB_DIR", str(tmp_path / "web"))
    for m in ["app.main", "app.config"]:
        sys.modules.pop(m, None)
    import app.main as M
    from app import auth
    auth._failures.clear()
    yield M
    for m in ["app.main", "app.config"]:
        sys.modules.pop(m, None)


def client(M, plex_id, email):
    from app.auth import new_session
    M.directory.upsert_user({"id": plex_id, "username": plex_id, "email": email}, shared=True)
    c = TestClient(M.app)
    c.cookies.set("gst_session", new_session(M.directory, "plex", plex_id))
    return c


def seed(M, now):
    db = M.store.db
    M.directory.upsert_user({"id": "2001", "username": "sable", "title": "Sable Ray", "email": "sable@x.com"}, shared=True)
    plays = [  # (days ago, title, device, method, watched seconds)
        (0, "Friends", "Apple TV", "Direct play", 1800), (0, "Friends", "Apple TV", "Transcode", 1200),
        (3, "The Rookie", "TV 2023", "Transcode", 3600), (45, "Old Movie", "Chrome", "Direct play", 5400),
    ]
    for ago, title, dev, method, sec in plays:
        db.execute("INSERT INTO plays (server, user_id, username, title, kind, device, platform, method, started_at, last_seen, watched_sec, source) "
                   "VALUES ('ORION-3', '2001', 'sable', ?, 'Episode', ?, 'tvOS', ?, ?, ?, ?, 'live')",
                   (title, dev, method, now - ago * 86400 - 60, now - ago * 86400, sec))
    db.execute("INSERT INTO stripe_customers VALUES ('cus_1', 'sable@x.com', 'Sable', ?)", (now - 400 * 86400,))
    for i, amt in enumerate([1599, 1599, 1500]):
        db.execute("INSERT INTO stripe_charges (id, customer, email, amount, amount_refunded, currency, status, refunded, description, created) "
                   "VALUES (?, 'cus_1', NULL, ?, 0, 'usd', 'succeeded', 0, 'Subscription update', ?)", (f"ch_{i}", amt, now - i * 30 * 86400))
    db.execute("INSERT INTO stripe_charges (id, customer, email, amount, amount_refunded, currency, status, refunded, description, created) "
               "VALUES ('ch_other', 'cus_2', 'other@x.com', 999, 0, 'usd', 'succeeded', 0, 'Not hers', ?)", (now,))
    db.execute("INSERT INTO request_log (at, who_kind, who_id, who_name, media_type, tmdb_id, title, year, poster, seasons, is4k, status, source) "
               "VALUES (?, 'plex', '2001', 'Sable Ray', 'tv', 1, 'Dateline', '1992', '/abc.jpg', '26,27', 0, 'approved', 'site')", (now - 100,))
    db.execute("INSERT INTO activity_log (at, who_kind, who_id, who_name, type, label, detail, ip, device, source) "
               "VALUES (?, 'plex', '2001', 'Sable Ray', 'search', 'Searched movies & shows', 'From', '10.0.0.9', 'Chrome · iPhone', 'live')", (now - 50,))
    db.execute("INSERT INTO activity_log (at, who_kind, who_id, who_name, type, label, ip, source) "
               "VALUES (?, 'local', '2001', 'someone else', 'admin', 'Changed a setting', '10.0.0.1', 'live')", (now - 40,))
    db.commit()


def test_profile_is_admin_only(M):
    seed(M, int(time.time()))
    v = client(M, "2002", "viewer@x.com")
    assert v.get("/api/users/2001/profile").status_code == 403
    a = client(M, "9001", "Cluster@Mail.com")
    assert a.get("/api/users/404404/profile").status_code == 404


def test_profile_adds_up(M):
    now = int(time.time())
    seed(M, now)
    a = client(M, "9001", "cluster@mail.com")
    r = a.get("/api/users/2001/profile?tz=-360")
    assert r.status_code == 200
    p = r.json()
    assert p["user"]["name"] == "Sable Ray"
    w = p["watch"]
    assert w["plays"] == 4 and w["hours"] == 3.3 and w["transcode_pct"] == 50
    assert len(w["days"]) == 30 and w["plays_window"] == 3   # the 45-day-old play is outside the 30 days
    assert abs(sum(d["hours"] for d in w["days"]) - 1.83) < 0.02
    assert w["top"][0]["title"] == "The Rookie" and w["devices"][0]["device"] == "Apple TV"
    assert [c["amount"] for c in p["charges"]] == [1599, 1599, 1500]   # someone else's charge is not here
    assert p["requests_total"] == 1 and p["requests"][0]["seasons"] == [26, 27]
    assert p["requests"][0]["poster"].startswith("https://image.tmdb.org/") and p["requests"][0]["poster"].endswith("/abc.jpg")
    assert p["activity_total"] == 1 and "ip" not in p["activity"][0]   # a local login with the same id is not this person


def test_profile_without_any_data(M):
    M.directory.upsert_user({"id": "2003", "username": "quiet", "email": None}, shared=True)
    a = client(M, "9001", "cluster@mail.com")
    p = a.get("/api/users/2003/profile").json()
    assert p["watch"]["plays"] == 0 and p["watch"]["transcode_pct"] is None
    assert p["charges"] == [] and p["requests"] == [] and p["activity"] == []
