"""Несколько студий в одном боте: маршрутизация по entry.id, свои токены, группы, база знаний и режимы."""

from __future__ import annotations

import itertools

import pytest

from conftest import CLIENT_ID, OUR_ID, FakeIG, FakeTG, msg, text

ACC2_IG = "9100"


@pytest.fixture
def menv(env):
    env.igs: dict[int, FakeIG] = {}
    env.tgs: dict[str, FakeTG] = {}

    def ig_factory(acc):
        return env.igs.setdefault(acc.id, FakeIG())

    def tg_factory(chat_id):
        return env.tgs.setdefault(chat_id, FakeTG())

    env.service.ig_factory = ig_factory
    env.service.tg_factory = tg_factory
    env.service.prompt_template = "STUDIO {{STUDIO_NAME}}\n# Knowledge base\n{{KNOWLEDGE_BASE}}"
    env.db.update_account(1, ig_id=OUR_ID, ig_username="tattoo.by.gubska")
    acc2, created = env.db.upsert_account("page2", "Ink Studio", ACC2_IG, "ink.studio", "TOKEN2", default_mode="observe")
    assert created and acc2.mode == "observe"
    env.db.update_account(acc2.id, mode="bot", telegram_chat_id="-200", knowledge_base="Prices: from £1000")
    env.acc2 = env.db.get_account(acc2.id)
    env._m = itertools.count(1)
    return env


def payload(env, text_: str, account_ig: str, sender: str = CLIENT_ID, echo: bool = False) -> dict:
    mid = f"mm_{next(env._m)}"
    message = {"mid": mid, "text": text_}
    if echo:
        message["is_echo"] = True
        s, r = account_ig, sender
    else:
        s, r = sender, account_ig
    ts = int(env.clock() * 1000)
    return {"object": "instagram", "entry": [{"id": account_ig, "time": ts, "messaging": [
        {"sender": {"id": s}, "recipient": {"id": r}, "timestamp": ts, "message": message}]}]}


async def say(env, text_: str, account_ig: str, **kw) -> None:
    await env.service.handle_instagram(payload(env, text_, account_ig, **kw))
    await env.service.drain()


async def test_second_account_uses_own_token_group_and_knowledge(menv):
    menv.claude.queue(msg(text("From £1000!")))
    await say(menv, "How much?", ACC2_IG)
    ig2 = menv.igs[menv.acc2.id]
    tg2 = menv.tgs.get("-200", FakeTG())
    assert ig2.sent and ig2.sent[0][1].endswith("From £1000!")
    assert menv.ig.sent == []  # токен Губской не использовался
    system = menv.claude.calls[0]["system"][0]["text"]
    assert "Prices: from £1000" in system and "STUDIO" in system
    conv = menv.db.find_conversation(CLIENT_ID, menv.acc2.id)
    assert conv and conv.account_id == menv.acc2.id
    assert tg2.sent == [] and menv.tg.sent == []  # режим одобрения выключен: черновиков нет


async def test_drafts_go_to_the_studio_group(menv, settings):
    settings.approval_mode = True
    menv.claude.queue(msg(text("Hi!")))
    await say(menv, "Hi", ACC2_IG)
    assert "Черновик ответа" in menv.tgs["-200"].sent[-1]["text"]
    assert menv.tg.sent == []


async def test_first_account_still_works(menv):
    menv.claude.queue(msg(text("Hello from Gubska")))
    await say(menv, "Hi", OUR_ID)
    assert menv.ig.sent[0][1].endswith("Hello from Gubska")
    assert "STUDIO" not in str(menv.claude.calls[0]["system"])  # промпт аккаунта 1 из файла по умолчанию


async def test_same_person_writes_to_two_studios(menv):
    menv.claude.queue(msg(text("A")), msg(text("B")))
    await say(menv, "Hi", OUR_ID)
    await say(menv, "Hi", ACC2_IG)
    convs = menv.db.all("SELECT account_id FROM conversations WHERE ig_user_id = ?", (CLIENT_ID,))
    assert sorted(r["account_id"] for r in convs) == [1, menv.acc2.id]


async def test_unknown_account_skipped(menv):
    await say(menv, "Hi", "55555")
    assert menv.claude.calls == [] and menv.db.all("SELECT * FROM conversations") == []


async def test_observe_mode_only_counts(menv):
    menv.db.update_account(menv.acc2.id, mode="observe")
    await say(menv, "How much is a tattoo?", ACC2_IG)
    await say(menv, "Hi! From £1000", ACC2_IG, echo=True)
    assert menv.claude.calls == [] and menv.db.all("SELECT * FROM conversations") == []
    acts = [r["author"] for r in menv.db.all("SELECT author FROM activity WHERE account_id = ? ORDER BY id", (menv.acc2.id,))]
    assert acts == ["client", "human"]
    assert not menv.db.all("SELECT * FROM messages")  # текст не хранится


async def test_off_mode_ignores(menv):
    menv.db.update_account(menv.acc2.id, mode="off")
    await say(menv, "Hi", ACC2_IG)
    assert menv.db.all("SELECT * FROM activity") == []


async def test_studio_group_cannot_touch_other_studio(menv):
    menv.claude.queue(msg(text("Hello")))
    await say(menv, "Hi", OUR_ID)
    conv1 = menv.db.find_conversation(CLIENT_ID, 1)
    await menv.service.handle_telegram({"callback_query": {
        "id": "cb", "data": f"take:{conv1.id}", "from": {"username": "other"},
        "message": {"message_id": 1, "chat": {"id": -200}}}})
    assert menv.db.get_conversation(conv1.id).status == "bot"
    assert menv.tgs["-200"].answers == ["Это диалог другой студии"]


async def test_personal_command_scoped_to_studio(menv):
    await menv.service.handle_telegram({"message": {"chat": {"id": -200}, "text": "/personal @bestie"}})
    assert menv.db.is_personal_contact("x", "bestie", menv.acc2.id)
    assert not menv.db.is_personal_contact("x", "bestie", 1)


async def test_connect_again_updates_not_duplicates(menv):
    acc, created = menv.db.upsert_account("page2", "Ink Studio", ACC2_IG, "ink.studio", "TOKEN2-new")
    assert not created and acc.id == menv.acc2.id and acc.page_token == "TOKEN2-new"
    assert acc.mode == "bot"  # режим не сбрасывается при переподключении


async def test_summary_lists_accounts(menv):
    menv.claude.queue(msg(text("A")), msg(text("B")))
    await say(menv, "Hi", OUR_ID)
    await say(menv, "Hi", ACC2_IG)
    await menv.service.daily_summary()
    summary = menv.tg.sent[-1]["text"]
    assert "По аккаунтам" in summary and "@ink.studio" in summary and "@tattoo.by.gubska" in summary


async def test_learned_rules_are_per_account(menv):
    from app.learning import Learner

    learner = Learner(menv.service, "BASE")
    menv.service.learner = learner
    menv.db.execute("INSERT INTO learned_rules(account_id, kind, rule, why, status, created_at) "
                    "VALUES (?, 'fact', 'Closed on Sundays', '', 'accepted', 0)", (menv.acc2.id,))
    assert "Closed on Sundays" in learner.system_prompt(menv.acc2.id)
    assert "Closed on Sundays" not in learner.system_prompt(1)
