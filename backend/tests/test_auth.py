"""User accounts: sign-up switch, sign-in, CSRF, lockout, per-user data, limits, the
strategy-code policy and the admin API."""

from __future__ import annotations

from collections.abc import AsyncIterator

import fakeredis
import httpx
import pytest

from tests.conftest import TEST_KEY
from tests.fakes import fake_registry
from voidtrader.api.app import create_app
from voidtrader.auth import passwords
from voidtrader.core.config import Settings
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

API = "/api/v1"
PW = "correct horse battery"


@pytest.fixture
async def app(settings: Settings):
    app = create_app(
        settings,
        redis_factory=lambda: fakeredis.FakeAsyncRedis(decode_responses=True),
        registry_factory=lambda _: fake_registry(),
    )
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with app.state.sessionmaker() as session:
            await seed(session, "fixture")
        yield app


def _client(app, **headers: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test.local", headers=headers
    )


@pytest.fixture
async def admin(app) -> AsyncIterator[httpx.AsyncClient]:
    """Signed in with VT_API_KEY: the primary admin."""
    async with _client(app, **{"X-API-Key": TEST_KEY}) as c:
        yield c


class Browser:
    """A browser: cookies, and the CSRF header echoed from the cookie."""

    def __init__(self, app) -> None:
        self.c = _client(app)

    def _h(self) -> dict[str, str]:
        token = self.c.cookies.get("vt_csrf")
        return {"X-CSRF-Token": token} if token else {}

    async def get(self, path: str, **kw):
        return await self.c.get(API + path, **kw)

    async def post(self, path: str, json=None, csrf: bool = True):
        return await self.c.post(API + path, json=json, headers=self._h() if csrf else {})

    async def patch(self, path: str, json=None):
        return await self.c.patch(API + path, json=json, headers=self._h())

    async def delete(self, path: str):
        return await self.c.delete(API + path, headers=self._h())

    async def aclose(self) -> None:
        await self.c.aclose()


async def _open_signups(admin, **extra) -> None:
    r = await admin.patch(f"{API}/admin/settings", json={"signup_enabled": True, **extra})
    assert r.status_code == 200, r.text


async def _signup(app, name: str) -> Browser:
    b = Browser(app)
    r = await b.post("/auth/signup", json={"username": name, "password": PW}, csrf=False)
    assert r.status_code == 201, r.text
    return b


# --------------------------------------------------------------------------- passwords


def test_password_hashing_and_rules() -> None:
    h = passwords.hash_password(PW)
    assert passwords.verify_password(PW, h)
    assert not passwords.verify_password(PW + "x", h)
    assert not passwords.verify_password(PW, passwords.UNUSABLE)
    assert passwords.password_problem("short") is not None
    assert passwords.password_problem("password123") is not None
    assert passwords.password_problem("aaaaaaaaaaaa") is not None
    assert passwords.password_problem("alice-is-great-1", "alice") is not None
    assert passwords.password_problem(PW, "alice") is None


# --------------------------------------------------------------------------- sign-up


async def test_signup_is_off_until_the_admin_turns_it_on(app, admin) -> None:
    b = Browser(app)
    assert (await b.get("/auth/config")).json()["signup_enabled"] is False
    r = await b.post("/auth/signup", json={"username": "alice", "password": PW}, csrf=False)
    assert r.status_code == 403
    await _open_signups(admin)
    assert (await b.get("/auth/config")).json()["signup_enabled"] is True
    r = await b.post("/auth/signup", json={"username": "Alice", "password": PW}, csrf=False)
    assert r.status_code == 201, r.text
    me = (await b.get("/auth/me")).json()
    assert me["username"] == "alice" and me["role"] == "user" and me["can_run_code"] is False
    # A starter account and watchlist.
    accounts = (await b.get("/accounts")).json()
    assert [a["name"] for a in accounts] == ["Paper"]
    assert len((await b.get("/watchlists")).json()) == 1
    # Taken, case-insensitively; and weak passwords are refused.
    b2 = Browser(app)
    r = await b2.post("/auth/signup", json={"username": "ALICE", "password": PW}, csrf=False)
    assert r.status_code == 409
    r = await b2.post("/auth/signup", json={"username": "bob", "password": "password123"})
    assert r.status_code == 422
    await b.aclose()
    await b2.aclose()


async def test_signup_waiting_for_approval(app, admin) -> None:
    await _open_signups(admin, signup_requires_approval=True)
    b = Browser(app)
    r = await b.post("/auth/signup", json={"username": "carol", "password": PW}, csrf=False)
    assert r.status_code == 202
    assert (await b.get("/auth/me")).status_code == 401  # not signed in
    r = await b.post("/auth/login", json={"username": "carol", "password": PW}, csrf=False)
    assert r.status_code == 403
    users = (await admin.get(f"{API}/admin/users")).json()
    carol = next(u for u in users if u["username"] == "carol")
    assert carol["is_active"] is False
    await admin.patch(f"{API}/admin/users/{carol['id']}", json={"is_active": True})
    r = await b.post("/auth/login", json={"username": "carol", "password": PW}, csrf=False)
    assert r.status_code == 200
    await b.aclose()


# --------------------------------------------------------------------------- sign-in


async def test_login_logout_csrf_and_lockout(app, admin) -> None:
    await _open_signups(admin)
    (await _signup(app, "dave")).c.cookies.clear()
    b = Browser(app)
    r = await b.post("/auth/login", json={"username": "dave", "password": "nope-nope-nope"})
    assert r.status_code == 401
    r = await b.post("/auth/login", json={"username": "nobody", "password": PW})
    assert r.status_code == 401
    r = await b.post("/auth/login", json={"username": "DAVE", "password": PW}, csrf=False)
    assert r.status_code == 200
    assert "vt_session" in b.c.cookies and "vt_csrf" in b.c.cookies
    # Reading needs only the cookie; writing also needs the CSRF header.
    assert (await b.get("/accounts")).status_code == 200
    r = await b.post("/accounts", json={"name": "x"}, csrf=False)
    assert r.status_code == 403
    r = await b.post("/accounts", json={"name": "x"})
    assert r.status_code == 201
    await b.post("/auth/logout")
    assert (await b.get("/accounts")).status_code == 401
    # Five wrong passwords lock the account for a while, even for the right one.
    for _ in range(5):
        await b.post("/auth/login", json={"username": "dave", "password": "wrong-wrong-1"})
    r = await b.post("/auth/login", json={"username": "dave", "password": PW})
    assert r.status_code == 429
    users = (await admin.get(f"{API}/admin/users")).json()
    dave = next(u for u in users if u["username"] == "dave")
    assert dave["locked_until"] is not None
    await admin.patch(f"{API}/admin/users/{dave['id']}", json={"unlock": True})
    assert (
        await b.post("/auth/login", json={"username": "dave", "password": PW})
    ).status_code == 200
    await b.aclose()


async def test_change_password_signs_out_other_browsers(app, admin) -> None:
    await _open_signups(admin)
    one = await _signup(app, "erin")
    two = Browser(app)
    await two.post("/auth/login", json={"username": "erin", "password": PW})
    new = "another long passphrase"
    r = await one.post("/auth/password", json={"current_password": "bad", "new_password": new})
    assert r.status_code == 403
    r = await one.post("/auth/password", json={"current_password": PW, "new_password": new})
    assert r.status_code == 204
    assert (await one.get("/auth/me")).status_code == 200
    assert (await two.get("/auth/me")).status_code == 401
    await one.aclose()
    await two.aclose()


async def test_api_key_can_be_turned_off(settings: Settings) -> None:
    settings.allow_api_key_auth = False
    app = create_app(
        settings, redis_factory=lambda: None, registry_factory=lambda _: fake_registry()
    )
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with _client(app, **{"X-API-Key": TEST_KEY}) as c:
            assert (await c.get(f"{API}/accounts")).status_code == 401


# --------------------------------------------------------------------------- isolation


async def test_users_only_see_their_own_things(app, admin) -> None:
    await _open_signups(admin)
    a = await _signup(app, "alice")
    b = await _signup(app, "bob")
    a_acct = (await a.get("/accounts")).json()[0]["id"]
    b_acct = (await b.get("/accounts")).json()[0]["id"]
    assert a_acct != b_acct
    assert [x["id"] for x in (await b.get("/accounts")).json()] == [b_acct]
    for path in (
        f"/accounts/{a_acct}",
        f"/accounts/{a_acct}/positions",
        f"/accounts/{a_acct}/activity",
        f"/orders?account_id={a_acct}",
        f"/fills?account_id={a_acct}",
    ):
        assert (await b.get(path)).status_code == 404, path
    assert (await b.post(f"/accounts/{a_acct}/reset")).status_code == 404
    assert (await b.delete(f"/accounts/{a_acct}")).status_code == 404
    # Strategies (from the library), backtests and watchlists.
    tpl = next(t for t in (await a.get("/strategy-templates")).json() if t["id"] == "sma_cross")
    s = await a.post("/strategies", json={"name": "mine", "code": tpl["code"]})
    assert s.status_code == 201, s.text
    sid = s.json()["id"]
    assert (await b.get("/strategies")).json() == []
    assert (await b.get(f"/strategies/{sid}")).status_code == 404
    assert (await b.delete(f"/strategies/{sid}")).status_code == 404
    wl = (await a.get("/watchlists")).json()[0]["id"]
    assert (await b.delete(f"/watchlists/{wl}")).status_code == 404
    # Bots, API keys and webhooks can't use someone else's account.
    r = await b.post("/bots", json={"name": "x", "strategy_id": sid, "account_id": b_acct})
    assert r.status_code == 404
    r = await b.post("/api-keys", json={"name": "k", "account_id": a_acct})
    assert r.status_code == 404
    r = await b.post("/webhooks", json={"name": "h", "account_id": a_acct})
    assert r.status_code == 404
    # The primary admin doesn't see users' accounts either.
    ids = {x["id"] for x in (await admin.get(f"{API}/accounts")).json()}
    assert a_acct not in ids and b_acct not in ids
    await a.aclose()
    await b.aclose()


async def test_orders_of_others_are_invisible(app, admin) -> None:
    await _open_signups(admin)
    a = await _signup(app, "alice")
    b = await _signup(app, "bob")
    acct = (await a.get("/accounts")).json()[0]["id"]
    inst = (await a.get("/instruments", params={"q": "BTC"})).json()[0]["id"]
    r = await a.post(
        "/orders",
        json={
            "account_id": acct,
            "instrument_id": inst,
            "side": "buy",
            "type": "limit",
            "qty": "0.01",
            "limit_price": "10",
        },
    )
    oid = r.json().get("id") or r.json()["order"]["id"]
    assert (await b.get(f"/orders/{oid}")).status_code == 404
    assert (await b.delete(f"/orders/{oid}")).status_code == 404
    assert (await b.patch(f"/orders/{oid}", json={"qty": "1"})).status_code == 404
    order = {
        "account_id": acct,
        "instrument_id": inst,
        "side": "buy",
        "type": "limit",
        "qty": "1",
        "limit_price": "10",
    }
    assert (await b.post("/orders", json=order)).status_code == 404
    await a.aclose()
    await b.aclose()


# --------------------------------------------------------------------------- code + limits


async def test_strategy_code_policy(app, admin) -> None:
    await _open_signups(admin)
    a = await _signup(app, "alice")
    tpl = next(t for t in (await a.get("/strategy-templates")).json() if t["id"] == "sma_cross")
    custom = tpl["code"] + "\nimport os\n"
    r = await a.post("/strategies", json={"name": "evil", "code": custom})
    assert r.status_code == 403
    s = (await a.post("/strategies", json={"name": "ok", "code": tpl["code"]})).json()
    r = await a.patch(f"/strategies/{s['id']}", json={"code": custom})
    assert r.status_code == 403
    assert (await a.patch(f"/strategies/{s['id']}", json={"name": "renamed"})).status_code == 200
    # The admin lets her write code.
    me = (await a.get("/auth/me")).json()
    await admin.patch(f"{API}/admin/users/{me['id']}", json={"can_run_code": True})
    assert (await a.get("/auth/me")).json()["can_run_code"] is True
    r = await a.patch(f"/strategies/{s['id']}", json={"code": custom})
    assert r.status_code == 200
    await a.aclose()


async def test_per_user_limits(app, admin) -> None:
    await _open_signups(admin, max_accounts_per_user=2, max_watchlists_per_user=1)
    a = await _signup(app, "alice")
    assert (await a.post("/accounts", json={"name": "two"})).status_code == 201
    r = await a.post("/accounts", json={"name": "three"})
    assert r.status_code == 409 and "at most 2 accounts" in r.json()["detail"]
    assert (await a.post("/watchlists", json={"name": "more"})).status_code == 409
    # Admins have no limits.
    for i in range(3):
        assert (await admin.post(f"{API}/accounts", json={"name": f"a{i}"})).status_code == 201
    await a.aclose()


# --------------------------------------------------------------------------- admin


async def test_admin_api(app, admin) -> None:
    r = await admin.post(
        f"{API}/admin/users",
        json={"username": "frank", "password": PW, "can_run_code": True, "notes": "friend"},
    )
    assert r.status_code == 201, r.text
    frank = r.json()
    assert frank["usage"]["accounts"] == 1 and frank["notes"] == "friend"
    f = Browser(app)
    await f.post("/auth/login", json={"username": "frank", "password": PW})
    # Not an admin.
    assert (await f.get("/admin/users")).status_code == 403
    assert (await f.patch("/admin/settings", json={"signup_enabled": True})).status_code == 403
    # Promote, then he can.
    await admin.patch(f"{API}/admin/users/{frank['id']}", json={"role": "admin"})
    assert (await f.get("/admin/users")).status_code == 200
    # Settings are validated.
    r = await admin.patch(f"{API}/admin/settings", json={"signup_enabled": "yes"})
    assert r.status_code == 422
    r = await admin.patch(f"{API}/admin/settings", json={"nope": 1})
    assert r.status_code == 422
    # The primary admin can't be demoted, disabled or deleted.
    me = next(u for u in (await admin.get(f"{API}/admin/users")).json() if u["is_primary"])
    r = await f.patch(f"/admin/users/{me['id']}", json={"role": "user"})
    assert r.status_code == 409
    assert (await f.delete(f"/admin/users/{me['id']}")).status_code == 409
    # Reset his password: signed out everywhere, the new one works.
    await admin.patch(f"{API}/admin/users/{frank['id']}", json={"password": "a brand new phrase"})
    assert (await f.get("/auth/me")).status_code == 401
    r = await f.post("/auth/login", json={"username": "frank", "password": "a brand new phrase"})
    assert r.status_code == 200
    # Disable: signed out and can't sign in.
    await admin.patch(f"{API}/admin/users/{frank['id']}", json={"role": "user", "is_active": False})
    assert (await f.get("/auth/me")).status_code == 401
    # Delete: gone with his accounts.
    assert (await admin.delete(f"{API}/admin/users/{frank['id']}")).status_code == 204
    names = [u["username"] for u in (await admin.get(f"{API}/admin/users")).json()]
    assert "frank" not in names
    stats = (await admin.get(f"{API}/admin/stats")).json()
    assert stats["users"] == 1
    actions = [e["action"] for e in (await admin.get(f"{API}/admin/audit")).json()]
    assert {"user_created", "user_updated", "user_deleted", "login"} <= set(actions)
    await f.aclose()


async def test_disabled_users_api_keys_stop_working(app, admin) -> None:
    r = await admin.post(f"{API}/admin/users", json={"username": "gina", "password": PW})
    gina = r.json()
    g = Browser(app)
    await g.post("/auth/login", json={"username": "gina", "password": PW})
    acct = (await g.get("/accounts")).json()[0]["id"]
    key = (await g.post("/api-keys", json={"name": "k", "account_id": acct})).json()
    headers = {"APCA-API-KEY-ID": key["key_id"], "APCA-API-SECRET-KEY": key["secret"]}
    assert (await g.c.get("/api/bot/v2/account", headers=headers)).status_code == 200
    await admin.patch(f"{API}/admin/users/{gina['id']}", json={"is_active": False})
    assert (await g.c.get("/api/bot/v2/account", headers=headers)).status_code == 403
    await g.aclose()
