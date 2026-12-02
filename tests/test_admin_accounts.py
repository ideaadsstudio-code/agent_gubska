"""Подключение страниц через Facebook Login и панель аккаунтов."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx2 as httpx
from fastapi.testclient import TestClient

from app.admin_accounts import FacebookConnect
from app.main import create_app
from conftest import FakeIG

PAGES = {"data": [
    {"id": "p1", "name": "Tattoo by Gubska", "access_token": "PT1",
     "instagram_business_account": {"id": "9000", "username": "tattoo.by.gubska"}},
    {"id": "p2", "name": "Ink Studio", "access_token": "PT2",
     "instagram_business_account": {"id": "9100", "username": "ink.studio"}},
    {"id": "p3", "name": "Personal page", "access_token": "PT3"},
]}


def fb_handler(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/oauth/access_token"):
            if request.url.params.get("grant_type") == "fb_exchange_token":
                return httpx.Response(200, json={"access_token": "LONG"})
            if request.url.params.get("code") == "bad":
                return httpx.Response(400, json={"error": {"message": "Invalid code", "code": 100}})
            return httpx.Response(200, json={"access_token": "SHORT"})
        if request.url.path.endswith("/me/accounts"):
            return httpx.Response(200, json=PAGES)
        return httpx.Response(404)
    return handler


def make(env, settings, monkeypatch):
    settings.playground_token = settings.admin_token = "adm"
    settings.meta_app_id = "1204090178622340"
    settings.ig_app_secret = "SECRET"
    settings.public_url = "https://bot.example"
    seen: list = []
    fb = FacebookConnect(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(fb_handler(seen))))
    igs: dict = {}
    env.service.ig_factory = lambda acc: igs.setdefault(acc.id, FakeIG())
    import app.admin_accounts as aa

    monkeypatch.setattr(aa, "FacebookConnect", lambda _settings: fb)
    app = create_app(settings, env.service, run_scheduler=False)
    return app, seen, igs


def start_state(c) -> str:
    page = c.get("/connect", params={"token": "adm"}).text
    href = page.split('href="https://www.facebook.com')[1].split('"')[0].replace("&amp;", "&")
    q = parse_qs(urlparse(href).query)
    assert q["client_id"] == ["1204090178622340"] and q["redirect_uri"] == ["https://bot.example/connect/callback"]
    assert "instagram_manage_messages" in q["scope"][0]
    return q["state"][0]


def test_connect_requires_admin(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        r = c.get("/connect", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fconnect"
        assert c.get("/admin/accounts", params={"token": "x"}, follow_redirects=False).headers["location"].startswith("/login")
        assert c.post("/admin/accounts/1", content="mode=off",
                      headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 403


def test_login_flow(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        page = c.get("/login", params={"next": "/connect"})
        assert page.status_code == 200 and 'type="password"' in page.text
        bad = c.post("/login", data={"password": "nope", "next": "/connect"})
        assert bad.status_code == 401 and "Неверный пароль" in bad.text
        ok = c.post("/login", data={"password": "adm", "next": "/connect"}, follow_redirects=False)
        assert ok.status_code == 303 and ok.headers["location"] == "/connect"
        assert "Continue with Facebook" in c.get("/connect").text  # дальше без пароля в адресе
        accounts = c.get("/admin/accounts").text
        assert 'href="/logout"' in accounts and 'href="/connect"' in accounts and "token=" not in accounts
        # Чужой адрес в next не принимается.
        assert c.post("/login", data={"password": "adm", "next": "//evil.example"},
                      follow_redirects=False).headers["location"] == "/admin/accounts"
        c.get("/logout")
        assert c.get("/admin/accounts", follow_redirects=False).status_code == 303


def test_token_in_url_becomes_cookie(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        r = c.get("/admin/accounts", params={"token": "adm", "lang": "en"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/accounts?lang=en"
        assert "ideaads_session" in r.headers.get("set-cookie", "")


def test_login_rate_limit(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        for _ in range(10):
            c.post("/login", data={"password": "nope"})
        assert c.post("/login", data={"password": "adm"}).status_code == 429


def test_callback_page_links_back(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        state = start_state(c)
        page = c.get("/connect/callback", params={"state": state, "code": "OK"}).text
    assert 'href="/admin/accounts"' in page and 'href="/connect"' in page


def test_connect_creates_accounts_and_updates_existing(env, settings, monkeypatch):
    env.db.update_account(1, ig_id="9000")  # Губская уже аккаунт 1
    app, seen, igs = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        state = start_state(c)
        r = c.get("/connect/callback", params={"state": state, "code": "abc"})
        assert "Страницы подключены" in r.text and "ink.studio" in r.text and "Personal page" in r.text
        again = c.get("/connect/callback", params={"state": state, "code": "abc"})
        assert "устарела" in again.text  # state одноразовый
    accs = {a.ig_id: a for a in env.db.list_accounts()}
    assert accs["9000"].id == 1 and accs["9000"].page_token == "PT1" and accs["9000"].mode == "bot"
    assert accs["9100"].page_token == "PT2" and accs["9100"].mode == "observe"
    assert len(accs) == 2  # страница без Instagram пропущена


def test_connect_error_does_not_leak_secret(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        state = start_state(c)
        r = c.get("/connect/callback", params={"state": state, "code": "bad"})
    assert "Invalid code" in r.text and "SECRET" not in r.text
    assert all("SECRET" not in t for t in env.tg.texts())


def test_accounts_panel_edit_mode_group_and_kb(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    acc, _ = env.db.upsert_account("p2", "Ink Studio", "9100", "ink.studio", "PT2")
    with TestClient(app) as c:
        page = c.get("/admin/accounts", params={"token": "adm"}).text
        assert "ink.studio" in page and "Только статистика" in page
        r = c.post(f"/admin/accounts/{acc.id}", params={"token": "adm"},
                   content="mode=bot&telegram_chat_id=-1002&studio_name=Ink",
                   headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False)
        assert r.status_code == 303
        assert c.post(f"/admin/accounts/{acc.id}", params={"token": "adm"}, content="mode=hack",
                      headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 400
        c.post(f"/admin/accounts/{acc.id}/kb", params={"token": "adm"},
               content="knowledge_base=Prices%3A+from+%C2%A31000",
               headers={"Content-Type": "application/x-www-form-urlencoded"})
        page = c.get("/admin/accounts", params={"token": "adm"}).text
    a = env.db.get_account(acc.id)
    assert a.mode == "bot" and a.telegram_chat_id == "-1002" and a.studio_name == "Ink"
    assert a.knowledge_base == "Prices: from £1000"
    assert "заполнена" in page


def test_stats_unanswered(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    now = env.clock()
    env.db.log_activity(1, "c1", "client", now - 3 * 86400)
    env.db.log_activity(1, "c1", "human", now - 3 * 86400 + 600)
    env.db.log_activity(1, "c2", "client", now - 2 * 86400)  # без ответа
    with TestClient(app) as c:
        page = c.get("/admin/accounts", params={"token": "adm"}).text
    assert "<b>2</b><span>диалогов</span>" in page
    assert "<div class='stat alert'><b>1</b><span>без ответа &gt;24 ч</span>" in page


def test_language_switch(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        ru = c.get("/admin/accounts", params={"token": "adm"}).text
        assert "Аккаунты" in ru
        en = c.get("/admin/accounts", params={"token": "adm", "lang": "en"})
        assert "Accounts" in en.text and "Connect Pages" in en.text and "Аккаунты" not in en.text
        assert 'lang="en"' in en.text
        # Язык запоминается в cookie.
        again = c.get("/admin/accounts", params={"token": "adm"}).text
        assert "Connect Pages" in again
        connect = c.get("/connect", params={"token": "adm"}).text
        assert "Sign in with" in connect and "Continue with Facebook" in connect
        back = c.get("/admin/accounts", params={"token": "adm", "lang": "ru"}).text
        assert "Подключить страницы" in back


def test_reviewer_sees_only_own_accounts(env, settings, monkeypatch):
    settings.reviewer_token = "rev"
    env.db.update_account(1, ig_id="9000", ig_username="tattoo.by.gubska")
    app, _, igs = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        r = c.post("/login", data={"password": "rev", "next": "/admin/analysis"}, follow_redirects=False)
        assert r.headers["location"] == "/admin/accounts"
        assert c.get("/admin/analysis", follow_redirects=False).headers["location"] == "/admin/accounts"
        assert c.get("/playground", follow_redirects=False).status_code in (303, 404)
        page = c.get("/admin/accounts").text
        assert "tattoo.by.gubska" not in page and 'href="/admin/analysis"' not in page
        assert c.post("/admin/accounts/1", content="mode=off",
                      headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 404
        page = c.get("/connect").text  # без ?token=: остаёмся проверяющим
        assert "Valid OAuth Redirect" not in page
        href = page.split('href="https://www.facebook.com')[1].split('"')[0].replace("&amp;", "&")
        state = parse_qs(urlparse(href).query)["state"][0]
        done = c.get("/connect/callback", params={"state": state, "code": "ok"}).text
        assert "ink.studio" in done
        accs = {a.ig_id: a for a in env.db.list_accounts()}
        assert accs["9000"].owner is None and accs["9000"].mode == "bot"  # чужая (агентства) не тронута по роли
        rev = accs["9100"]
        assert rev.is_reviewer and rev.review_drafts is False and rev.ice_breakers and rev.mode == "observe"
        page = c.get("/admin/accounts").text
        assert "ink.studio" in page and "tattoo.by.gubska" not in page
        r = c.post(f"/admin/accounts/{rev.id}", content="mode=bot&replies=auto&ice_breakers=1",
                   headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False)
        assert r.status_code == 303
    assert env.db.get_account(rev.id).mode == "bot"
    assert igs[rev.id].ice_breakers and igs[rev.id].ice_breakers[0][1] == "IB_PRICE"
    assert any("Meta reviewer" in t for t in env.tg.texts())


def test_kb_page_has_sample_button(env, settings, monkeypatch):
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        page = c.get("/admin/accounts/1/kb", params={"token": "adm"}).text
    assert 'id="sample"' in page and "Demo Tattoo Studio" in page


def test_page_without_instagram_explains_what_to_select(env, settings, monkeypatch):
    import test_admin_accounts as me

    monkeypatch.setattr(me, "PAGES", {"data": [{"id": "p9", "name": "Vladyslav Ideaads", "access_token": "PT9"}]})
    app, _, _ = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        state = start_state(c)
        page = c.get("/connect/callback", params={"state": state, "code": "ok", "lang": "en"}).text
    assert "Instagram не подключён" in page or "No Instagram account connected" in page
    assert any("подключено 0" in t for t in env.tg.texts())


def test_disconnect_account_deletes_its_data(env, settings, monkeypatch):
    app, _, igs = make(env, settings, monkeypatch)
    with TestClient(app) as c:
        state = start_state(c)
        c.get("/connect/callback", params={"state": state, "code": "ok"})
        acc = env.db.account_by_ig("9100")
        conv = env.db.get_or_create_conversation("client1", acc.id)
        env.db.add_message(conv.id, "client", "hi")
        env.db.log_activity(acc.id, "client1", "client")
        page = c.get("/admin/accounts").text
        assert f"/admin/accounts/{acc.id}/disconnect" in page and "/admin/accounts/1/disconnect" not in page
        r = c.post(f"/admin/accounts/{acc.id}/disconnect", follow_redirects=False)
        assert r.status_code == 303
        assert c.post("/admin/accounts/1/disconnect").status_code == 400
    assert env.db.get_account(acc.id) is None
    assert env.db.one("SELECT COUNT(*) AS n FROM conversations WHERE account_id = ?", (acc.id,))["n"] == 0
    assert env.db.one("SELECT COUNT(*) AS n FROM activity WHERE account_id = ?", (acc.id,))["n"] == 0
    assert getattr(igs[acc.id], "unsubscribed", False)
    assert env.service._resolve_account("9100") is None
    assert any("отключён" in t for t in env.tg.texts())
