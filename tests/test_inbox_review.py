"""«Диалоги», страница Facebook и ревью переписки по ZIP."""

from __future__ import annotations

import io
import json
import zipfile

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from app import history_analysis
from app.classifier import TopicClassifier
from app.history_analysis import Message, Thread, reply_metrics, within_period
from app.instagram import InstagramClient
from app.main import create_app
from conftest import FakeClaude, msg, text, topic


@pytest.fixture
def panel(env, settings):
    settings.admin_token, settings.reviewer_token = "adm", "rev"
    return create_app(settings, env.service, run_scheduler=False)


def login(c, password="adm"):
    assert c.post("/login", data={"password": password}, follow_redirects=False).status_code == 303


async def start_dialog(env) -> int:
    env.claude.queue(msg(text("A 15 cm piece is £200–500.")))
    await env.client_says("How much is 15 cm?")
    env.db.execute("UPDATE conversations SET scope = 'tattoo', username = 'kate'")
    return env.conv().id


async def test_reply_from_panel_reaches_instagram_and_pauses_bot(env, settings, panel):
    settings.approval_mode = True
    cid = await start_dialog(env)
    with TestClient(panel) as c:
        login(c)
        page = c.get("/admin/inbox").text
        assert "@kate" in page and "How much is 15 cm?" in page and "£200–500" in page  # переписка и черновик
        r = c.post(f"/admin/inbox/{cid}/send", data={"text": "Hi Kate! <b>Send</b> a reference please"}, follow_redirects=False)
        assert r.headers["location"].endswith("r=sent")
        thread = c.get(f"/admin/inbox/{cid}/thread").text
    assert env.ig.sent[-1][1] == "Hi Kate! <b>Send</b> a reference please"
    assert "&lt;b&gt;Send&lt;/b&gt;" in thread and "msg manager" in thread
    assert env.conv().status == "manager"
    assert env.db.one("SELECT status FROM drafts")["status"] == "superseded"
    # Эхо нашего же сообщения не дублирует его, а такой же текст из самого Instagram — новое сообщение.
    count = lambda: env.db.one("SELECT COUNT(*) AS n FROM messages WHERE author = 'manager'")["n"]  # noqa: E731
    await env.manager_echo("Hi Kate! <b>Send</b> a reference please", mid="echo_a")
    assert count() == 1
    await env.manager_echo("Hi Kate! <b>Send</b> a reference please", mid="echo_b")
    await env.manager_echo("Hi Kate! <b>Send</b> a reference please", mid="echo_c")
    assert count() == 3


async def test_panel_reply_window_and_failure(env, panel):
    cid = await start_dialog(env)
    env.ig.fail = True
    assert await env.service.send_as_manager(cid, "hello") == "failed"
    assert env.conv().status == "bot"
    assert env.db.one("SELECT COUNT(*) AS n FROM messages WHERE author = 'manager'")["n"] == 0
    env.ig.fail = False
    assert await env.service.send_as_manager(cid, "  ") == "empty"
    env.clock.advance(hours=25)
    sent = len(env.ig.sent)
    assert await env.service.send_as_manager(cid, "hello") == "closed"
    assert len(env.ig.sent) == sent
    with TestClient(panel) as c:
        login(c)
        assert "name='text'" not in c.get(f"/admin/inbox?c={cid}").text


async def test_bot_reply_dropped_when_person_answers_first(env):
    env.claude.queue(msg(text("Bot answer")))
    original = env.service.agent.respond

    async def respond_slowly(*a, **kw):
        result = await original(*a, **kw)
        assert await env.service.send_as_manager(env.conv().id, "Human answer") == ""
        return result

    env.service.agent.respond = respond_slowly
    await env.client_says("Hi, how much?")
    assert [t for _, t in env.ig.sent] == ["Human answer"]


async def test_reviewer_and_personal_dialogs_are_hidden(env, panel):
    cid = await start_dialog(env)
    with TestClient(panel) as c:
        assert c.get("/admin/inbox", follow_redirects=False).headers["location"].startswith("/login")
        assert c.post(f"/admin/inbox/{cid}/send", data={"text": "x"}).status_code == 403
        login(c, "rev")
        assert "@kate" not in c.get("/admin/inbox").text
        for path in (f"/admin/inbox?c={cid}", f"/admin/inbox/{cid}/thread", "/admin/accounts/1/page"):
            assert c.get(path).status_code == 404
        assert c.post(f"/admin/inbox/{cid}/send", data={"text": "x"}).status_code == 404
        assert c.get("/admin/review", follow_redirects=False).headers["location"] == "/admin/accounts"
        assert c.post("/admin/review/upload", content=b"x").status_code == 403
        env.db.update_account(1, owner="reviewer")  # свой аккаунт проверяющий видит
        assert "@kate" in c.get("/admin/inbox").text
    env.db.update_conversation(cid, scope="personal")
    with TestClient(panel) as c:
        login(c)
        assert c.get(f"/admin/inbox/{cid}/thread").status_code == 404 and "@kate" not in c.get("/admin/inbox").text


async def test_send_draft_and_return_from_panel(env, settings, panel):
    settings.approval_mode = True
    cid = await start_dialog(env)
    draft = env.db.one("SELECT id FROM drafts")["id"]
    with TestClient(panel) as c:
        login(c)
        r = c.post(f"/admin/inbox/{cid}/draft/{draft}", follow_redirects=False)
        assert r.headers["location"].endswith("r=sent") and "£200–500" in env.ig.sent[-1][1]
        c.post(f"/admin/inbox/{cid}/draft/{draft}")
        assert len(env.ig.sent) == 1  # повторное нажатие ничего не отправляет
        c.post(f"/admin/inbox/{cid}/take")
        assert env.conv().status == "manager"
        c.post(f"/admin/inbox/{cid}/return")
        assert env.conv().status == "bot"
        assert c.post(f"/admin/inbox/{cid}/hack").status_code == 404


async def test_facebook_page_card(env, panel):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/me/posts"):
            return httpx.Response(200, json={"data": [
                {"message": "Flash day <script>", "created_time": "2026-12-01T10:00:00+0000",
                 "full_picture": "https://cdn.example/p.jpg", "permalink_url": "javascript:alert(1)"}]})
        return httpx.Response(200, json={"id": "p1", "name": "Tattoo by Gubska", "followers_count": 321,
                                         "picture": {"data": {"url": "https://cdn.example/a.jpg"}}})

    env.service.ig = InstagramClient(lambda: "SECRET", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), mode="facebook")
    with TestClient(panel) as c:
        login(c)
        page = c.get("/admin/accounts/1/page").text
    assert "Tattoo by Gubska" in page and "321" in page and "Flash day &lt;script&gt;" in page and "2026-12-01" in page
    assert "javascript:" not in page and "SECRET" not in page and all("SECRET" not in str(r.url) for r in seen)


# ---------------------------------------------------------------- ревью
def th(*messages, name="kate"):
    return Thread(f"inbox/{name}_1", ["Studio", name], [Message(s, x, ts) for s, x, ts in messages])


def test_reply_metrics_and_period():
    day = 86400
    threads = [
        th(("kate", "price?", 0), ("Studio", "£200", 600)),
        th(("oleg", "price?", 0), ("oleg", "?", 100), ("Studio", "hi", 2 * day), ("oleg", "ok", 2 * day + 5), name="oleg"),
        th(("ann", "hello", 100 * day), name="ann"),
        th(("Studio", "are you coming?", 100 * day), ("bob", "yes", 100 * day + 60), name="bob"),
    ]
    assert reply_metrics(threads, "Studio") == {
        "dialogs": 4, "first_reply_median_minutes": 1445, "waited_over_day": 1, "never_replied": 1, "client_wrote_last": 3}
    assert [t.participants[1] for t in within_period(threads, 30)] == ["ann", "bob"]
    assert len(within_period(threads, 0)) == 4


def test_review_from_zip(env, settings, panel, monkeypatch):
    haiku = FakeClaude()
    haiku.queue(topic("tattoo"), topic("not_tattoo"))
    env.service.classifier = TopicClassifier(haiku)
    sent = []

    async def fake_call(client, **params):
        sent.append(params)
        if "conversations" in params["output_config"]["format"]["schema"]["properties"]:
            return msg(text(json.dumps({"conversations": [{"n": 1, "outcome": "client_silent", "lost_after": "price"},
                                                          {"n": 99, "outcome": "booked", "lost_after": "none"}], "notes": "n"})))
        return msg(text(json.dumps({k: f"раздел {k}" for k in history_analysis.REVIEW_KEYS})))

    monkeypatch.setattr(history_analysis, "call_model", fake_call)
    buf = io.BytesIO()
    now = 1_790_000_000_000
    with zipfile.ZipFile(buf, "w") as z:
        for folder, who, said in (("kate_1", "Kate Smith", "How much? my phone +380 67 123 45 67"), ("mum_2", "Mum", "СЕКРЕТ дома")):
            z.writestr(f"messages/inbox/{folder}/message_1.json", json.dumps({
                "participants": [{"name": who}, {"name": "Studio"}],
                "messages": [{"sender_name": "Studio", "timestamp_ms": now + 3_600_000, "content": "£200"},
                             {"sender_name": who, "timestamp_ms": now, "content": said}]}))
    with TestClient(panel) as c:
        login(c)
        assert c.post("/admin/review/upload?days=7", content=buf.getvalue()).status_code == 400
        assert c.post("/admin/review/upload?days=90", content=buf.getvalue()).json()["ok"]
    state = json.loads(env.db.kv_get("review:latest"))
    assert state["status"] == "done" and state["result"]["outcomes"] == {"client_silent": 1}
    assert state["result"]["metrics"]["first_reply_median_minutes"] == 60
    batch = sent[0]["messages"][0]["content"]
    assert "#1" in batch and "£200" in batch and "+380" not in batch and "Kate" not in batch and "СЕКРЕТ" not in batch
    assert env.db.kv_get("analysis:latest") is None  # черновики базы знаний ревью не затирает
    with TestClient(panel) as c:
        login(c)
        page = c.get("/admin/review").text
    assert "раздел summary" in page and "Клиент замолчал" in page and "Названа цена" in page and "<b>1 ч</b>" in page
