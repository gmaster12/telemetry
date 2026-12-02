"""Refer a friend (app/referrals.py): personal links, the 60-day count, rewards once per level, admin overrides."""
import asyncio
import sys
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from tests.test_signup_flow import env, newbie, run  # noqa: F401  (env is a fixture)

DAY = 86400


class Notes:
    def __init__(self):
        self.posts, self.resolved = [], []

    def post(self, who, key, kind, title, body=None, action=None, href=None, urgent=False, **kw):
        self.posts.append({"who": who, "key": key, "title": title, "body": body, "href": href, "urgent": urgent})

    def resolve(self, who, key, title=None, body=None, now=None):
        self.resolved.append(key)


@pytest.fixture()
def R(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    from app.billing import Billing
    from app.referrals import Referrals
    from app.secrets import SecretBox
    from app.signup import Signup
    from app.store import Directory, Store
    store = Store(str(tmp_path / "t.db"), SecretBox())
    d = Directory(store)
    b = Billing(store)
    Signup(store, d, None, lambda: "x", billing=b)   # makes the signups table (with ref_code)
    svc = Referrals(store, d, billing=b)
    svc.notifier = Notes()
    return svc


NOW = int(time.time())


def person(svc, pid, email, first_seen=None, servers=("GALAXY",), **kw):
    svc.directory.upsert_user({"id": pid, "username": "u" + pid, "title": "Name" + pid, "email": email, "servers": list(servers), **kw}, shared=True)
    if first_seen is not None:
        svc.db.execute("UPDATE users SET first_seen = ? WHERE plex_id = ?", (first_seen, pid))
        svc.db.commit()


def stripe(svc, cus, email, sub, status="active", created=None, amount=1599, ended=None, canceled=None):
    db = svc.db
    db.execute("INSERT OR IGNORE INTO stripe_customers (id, email, name, created) VALUES (?,?,?,?)", (cus, email, email, created or NOW))
    db.execute("INSERT OR REPLACE INTO stripe_subscriptions (id, customer, status, plan, amount, currency, interval, interval_count, created, ended_at, canceled_at) "
               "VALUES (?,?,?,?,?,'usd','month',1,?,?,?)", (sub, cus, status, "Monthly", amount, created or NOW, ended, canceled))
    db.commit()


def signup_row(svc, pid, email, code, paid_at, sub="sub_f", cus="cus_f", created=None, state="active"):
    svc.db.execute("INSERT INTO signups (id, plex_id, username, title, email, state, customer, subscription, created, updated, paid_at, ref_code) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("s" + pid, pid, "u" + pid, "Friend" + pid, email, state, cus, sub,
                                                       created or paid_at - 600, paid_at, paid_at, code))
    svc.db.commit()


def referrer(svc, pid="100", email="ref@x.com"):
    person(svc, pid, email, first_seen=NOW - 400 * DAY)
    stripe(svc, "cus_r" + pid, email, "sub_r" + pid, created=NOW - 300 * DAY)
    return svc.code_for(pid)


def test_codes_are_stable_and_unique(R):
    a, b = R.code_for("1"), R.code_for("2")
    assert a == R.code_for("1") and a != b and len(a) == 6
    assert R.owner_of(a.lower()) == "1" and R.owner_of("nope!") is None and R.owner_of("ZZZZZZ") is None


def test_link_signup_becomes_a_waiting_referral_and_tells_the_member(R):
    code = referrer(R)
    stripe(R, "cus_f", "f@x.com", "sub_f", created=NOW - 5 * DAY)
    signup_row(R, "200", "f@x.com", code, NOW - 5 * DAY)
    assert run(R.scan()) == 1
    row = R.by_friend("200")
    assert row["referrer"] == "100" and row["state"] == "waiting" and row["started"] == NOW - 5 * DAY
    assert R.notifier.posts[-1]["who"] == "plex:100" and R.notifier.posts[-1]["href"] == "#/refer"
    assert run(R.scan()) == 0   # once


def test_own_link_and_known_people_do_not_count(R):
    code = referrer(R)
    signup_row(R, "100", "ref@x.com", code, NOW)                       # their own account
    person(R, "201", "old@x.com", first_seen=NOW - 90 * DAY)          # a member before
    signup_row(R, "201", "old@x.com", code, NOW)
    stripe(R, "cus_old", "gone@x.com", "sub_old", status="canceled", created=NOW - 200 * DAY)
    signup_row(R, "202", "gone@x.com", code, NOW, cus="cus_new")       # a Stripe customer before
    R.db.execute("INSERT INTO billing_links (email, plex_id, created) VALUES ('alt@x.com', '100', 1)")
    R.db.commit()
    signup_row(R, "203", "alt@x.com", code, NOW)                       # the referrer's other email
    run(R.scan())
    for pid in ("100", "201", "202", "203"):
        assert R.by_friend(pid)["state"] == "ineligible", pid
    assert not [p for p in R.notifier.posts if p["who"] == "plex:100"]


def test_referrer_needs_an_active_subscription(R, monkeypatch):
    person(R, "300", "paypal@x.com", first_seen=NOW - 400 * DAY, servers=())
    code = R.code_for("300")
    signup_row(R, "301", "a@x.com", code, NOW)

    async def nobody():
        return set(), set()
    monkeypatch.setattr(R, "_shared_now", nobody)
    run(R.scan())
    assert R.by_friend("301")["state"] == "ineligible"

    async def shared():   # PayPal payer still shared a server on plex.tv: counts as active
        return {"300"}, set()
    monkeypatch.setattr(R, "_shared_now", shared)
    signup_row(R, "302", "b@x.com", code, NOW)
    run(R.scan())
    assert R.by_friend("302")["state"] == "waiting"


def test_sixty_days(R):
    code = referrer(R)
    cases = {  # friend: (paid days ago, status, ended days ago or None, expected)
        "401": (30, "active", None, "waiting"),
        "402": (61, "active", None, "counted"),
        "403": (40, "canceled", 28, "lost"),       # stopped on day 12
        "404": (90, "canceled", 20, "counted"),    # ended on day 70: had passed 60
        "405": (61, "past_due", None, "waiting"),  # Stripe has not settled it yet
    }
    for pid, (ago, status, ended, _) in cases.items():
        stripe(R, "cus_" + pid, pid + "@x.com", "sub_" + pid, status=status, created=NOW - ago * DAY,
               ended=NOW - ended * DAY if ended else None)
        signup_row(R, pid, pid + "@x.com", code, NOW - ago * DAY, sub="sub_" + pid, cus="cus_" + pid)
    run(R.scan())
    R.qualify()
    for pid, (*_, want) in cases.items():
        assert R.by_friend(pid)["state"] == want, pid
    assert R.by_friend("403")["reason"] == "Stopped paying on day 12"
    # counted stays counted, whatever happens to the friend later
    stripe(R, "cus_402", "402@x.com", "sub_402", status="canceled", created=NOW - 61 * DAY, ended=NOW)
    R.qualify()
    assert R.by_friend("402")["state"] == "counted"


def test_rewards_once_per_level(R):
    code = referrer(R)
    for i in range(5):
        pid = str(500 + i)
        stripe(R, "cus_" + pid, pid + "@x.com", "sub_" + pid, created=NOW - 70 * DAY)
        signup_row(R, pid, pid + "@x.com", code, NOW - 70 * DAY, sub="sub_" + pid, cus="cus_" + pid)
    run(R.scan())
    R.qualify()
    assert R.counted("100") == 5
    assert set(R.rewards_of("100")) == {2, 5}
    assert R.reward("100") == []   # nothing new the second time
    admin = [p for p in R.notifier.posts if p["who"] == "admins"]
    assert len(admin) == 2 and all(p["urgent"] for p in admin)
    w = R.rewards_of("100")[2]
    R.apply(w["id"], "Glenn")
    assert R.rewards_of("100")[2]["applied_at"] and "referral:reward:100:2" in R.notifier.resolved
    assert R.pending() == 1
    me = run(R.me("100", "https://s.test/"))
    assert me["counted"] == 5 and me["link"] == "https://s.test/r/" + code
    assert [lv["applied"] for lv in me["levels"]] == [True, False]
    assert me["price"]["amount"] == 1599


def test_admin_assign_and_count_by_hand(R):
    referrer(R)
    person(R, "600", "s@x.com", first_seen=NOW - 10 * DAY)
    stripe(R, "cus_600", "s@x.com", "sub_600", created=NOW - 65 * DAY)
    row = R.assign("600", "100", "Glenn")
    assert row["subscription"] == "sub_600" and row["state"] == "counted"   # 65 days already
    with pytest.raises(ValueError):
        R.assign("600", "100", "Glenn")   # already has a referrer
    with pytest.raises(ValueError):
        R.assign("100", "100", "Glenn")
    person(R, "601", "pp@x.com", first_seen=NOW - 10 * DAY)   # pays by PayPal: no Stripe
    row = R.assign("601", "100", "Glenn")
    assert row["state"] == "waiting" and row["subscription"] is None and "by hand" in row["reason"]
    R.qualify()
    assert R.by_friend("601")["state"] == "waiting"
    R.count(row["id"], by="Glenn")
    assert R.by_friend("601")["state"] == "counted" and set(R.rewards_of("100")) == {2}


def test_signup_keeps_the_first_ref_code(env):  # noqa: F811
    store, d, svc = env
    out, cookie = run(svc.begin(newbie(), "tok-new", "203.0.113.5", ref="ABC234"))
    assert out == "go" and svc.by_cookie(cookie)["ref_code"] == "ABC234"
    out, cookie = run(svc.begin(newbie(), "tok-new", "203.0.113.5", ref="ZZZ999"))
    assert svc.by_cookie(cookie)["ref_code"] == "ABC234"


def test_reward_reports_for_hermes(R, tmp_path):
    from app.referrals import reward_reports
    code = referrer(R)
    for i in range(2):
        pid = str(700 + i)
        stripe(R, "cus_" + pid, pid + "@x.com", "sub_" + pid, created=NOW - 70 * DAY)
        signup_row(R, pid, pid + "@x.com", code, NOW - 70 * DAY, sub="sub_" + pid, cus="cus_" + pid)
    run(R.scan())
    R.qualify()
    rep = reward_reports(str(tmp_path / "t.db"))
    assert len(rep) == 1 and rep[0]["level"] == 2 and rep[0]["plex_id"] == "100"
    assert rep[0]["subscriptions"][0]["id"] == "sub_r100" and len(rep[0]["friends"]) == 2


# ---------- routes ----------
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
    M.directory.upsert_user({"id": plex_id, "username": "u" + plex_id, "email": email, "servers": ["GALAXY"]}, shared=True)
    c = TestClient(M.app)
    c.cookies.set("gst_session", new_session(M.directory, "plex", plex_id))
    return c


def test_routes(M, monkeypatch):
    async def shared():
        return {"2001"}, set()
    monkeypatch.setattr(M.referrals, "_shared_now", shared)
    anon = TestClient(M.app)
    assert anon.get("/api/referrals/me").status_code == 401
    member = client(M, "2001", "m@x.com")
    resp = member.get("/api/referrals/me")
    assert resp.status_code == 200, resp.text
    me = resp.json()
    assert me["eligible"] is True and me["friends"] == [] and me["link"].endswith("/r/" + me["code"])
    r = anon.get("/r/" + me["code"].lower(), follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/signup.html?ref=" + me["code"]
    assert anon.get("/r/NOPE99", follow_redirects=False).headers["location"] == "/signup.html"
    H = {"X-Requested-With": "greystar"}
    assert member.get("/api/settings/referrals").status_code == 403
    assert member.post("/api/settings/referrals/assign", json={"friend": "1", "referrer": "2001"}, headers=H).status_code == 403
    admin = client(M, "9", "cluster@mail.com")
    M.directory.upsert_user({"id": "2002", "username": "friend", "email": "f@x.com"}, shared=True)
    out = admin.post("/api/settings/referrals/assign", json={"friend": "2002", "referrer": "2001"}, headers=H)
    assert out.status_code == 200 and out.json()["referrals"][0]["friend"] == "2002"
    assert admin.post("/api/settings/referrals/assign", json={"friend": "2002", "referrer": "2001"}, headers=H).status_code == 422
    rid = out.json()["referrals"][0]["id"]
    assert admin.post(f"/api/settings/referrals/{rid}/count", headers=H).json()["referrals"][0]["state"] == "counted"
    assert member.get("/api/referrals/me").json()["counted"] == 1
    assert admin.delete(f"/api/settings/referrals/{rid}", headers=H).json()["referrals"] == []
    assert admin.get("/api/settings/summary").json()["referrals"]["pending"] == 0
