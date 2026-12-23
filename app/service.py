"""Оркестратор: связывает webhook Instagram, агента, Telegram и базу."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable

from . import language, samples
from .agent import Agent, AgentError, AgentResult, render_system_prompt
from .classifier import TopicClassifier
from .config import Settings
from .db import Account, Conversation, Database
from .images import ImageStore
from .instagram import IncomingEvent, InstagramClient, parse_webhook, split_text
from . import tg_i18n
from .telegram import TelegramClient, conversation_buttons, draft_buttons, esc
from .tg_i18n import tr

log = logging.getLogger(__name__)

URGENCY_LABEL = {"high": "🔴 СРОЧНО", "normal": "🟡 обычная", "low": "⚪ не срочно"}  # переводятся через tr()
FAILURE_PLACEHOLDER = "(No reply was generated because of a technical error. The conversation was handed to the manager.)"
DELETED_PLACEHOLDER = "[message deleted by the client]"
IMAGE_REMOVED_PLACEHOLDER = "[image removed]"


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


# Аккаунт (страница студии), к которому относится текущее событие. Через него self.ig и self.tg
# отдают токен этой страницы и Telegram-группу этой студии. Аккаунт 1 — первый подключённый (Губская).
_current_account: contextvars.ContextVar[int] = contextvars.ContextVar("account", default=1)


class Service:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        agent: Agent,
        ig: InstagramClient,
        tg: TelegramClient,
        clock: Callable[[], float] = time.time,
        images: ImageStore | None = None,
        classifier: TopicClassifier | None = None,
        ig_factory: Callable[[Account], Any] | None = None,
        tg_factory: Callable[[str], Any] | None = None,
        prompt_template: str | None = None,
    ):
        self.settings = settings
        self.db = db
        self.agent = agent
        self._ig_default = ig
        tg_i18n.LANG = settings.telegram_lang
        self._tg_default = tg  # общая группа: аккаунт 1 без своей группы, сводки и технические алерты
        self.ig_factory = ig_factory
        self.tg_factory = tg_factory
        self.prompt_template = prompt_template
        self._ig_cache: dict[int, tuple[str, Any]] = {}
        self._tg_cache: dict[str, Any] = {}
        self.clock = clock
        self.images = images
        self.classifier = classifier
        self.learner = None  # app.learning.Learner, подключается в build_service
        if not settings.bot_launch_at:
            stored = db.kv_get("bot_launch_at")
            if not stored:
                stored = str(clock())
                db.kv_set("bot_launch_at", stored)
            settings.bot_launch_at = float(stored)
        self._locks: dict[int, asyncio.Lock] = {}
        self._generation: dict[int, int] = {}
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ аккаунты
    @property
    def ig(self):
        acc_id = _current_account.get()
        if acc_id == 1 or not self.ig_factory:
            return self._ig_default
        acc = self.db.get_account(acc_id)
        if not acc or not acc.page_token:
            return self._ig_default
        cached = self._ig_cache.get(acc_id)
        if not cached or cached[0] != acc.page_token:
            cached = (acc.page_token, self.ig_factory(acc))
            self._ig_cache[acc_id] = cached
        return cached[1]

    @ig.setter
    def ig(self, value) -> None:
        self._ig_default = value

    @property
    def tg(self):
        acc = self.db.get_account(_current_account.get())
        if not acc or not acc.telegram_chat_id or not self.tg_factory:
            return self._tg_default
        chat = str(acc.telegram_chat_id)
        if chat not in self._tg_cache:
            self._tg_cache[chat] = self.tg_factory(chat)
        return self._tg_cache[chat]

    @tg.setter
    def tg(self, value) -> None:
        self._tg_default = value

    def _acc_id(self) -> int:
        return _current_account.get()

    def _account(self) -> Account:
        acc = self.db.get_account(self._acc_id())
        assert acc
        return acc

    def _launch_at(self, account_id: int) -> float:
        """С какого момента бот работает в аккаунте: переписка до этого — «старые контакты»."""
        if account_id == 1:
            return self.settings.bot_launch_at
        row = self.db.one("SELECT created_at FROM accounts WHERE id = ?", (account_id,))
        return float(row["created_at"]) if row else self.settings.bot_launch_at

    def base_prompt_for(self, account_id: int) -> str | None:
        """Промпт студии без выученных правил. None: промпт по умолчанию из файла (аккаунт 1)."""
        acc = self.db.get_account(account_id)
        if account_id == 1 and not (acc and acc.knowledge_base):
            return None
        if not self.prompt_template or not acc:
            return None
        return render_system_prompt(self.prompt_template, acc.knowledge_base or "",
                                    acc.studio_name or acc.label)

    def system_for(self, account_id: int) -> str | None:
        if self.learner:
            return self.learner.system_prompt(account_id)
        return self.base_prompt_for(account_id)

    def _resolve_account(self, ig_id: str) -> Account | None:
        acc = self.db.account_by_ig(ig_id) if ig_id else None
        if acc:
            return acc
        if ig_id and self.db.kv_get(f"disconnected_ig:{ig_id}"):
            return None  # аккаунт отключён: его события никуда не направляем
        default = self.db.get_account(1)
        # Пока у аккаунта 1 не записан Instagram ID (до первого запуска с токеном), всё неизвестное — его.
        if default and not default.ig_id:
            return default
        return None

    # ------------------------------------------------------------------ фон
    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Дождаться всех фоновых задач (для тестов и корректной остановки)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _lock(self, conversation_id: int) -> asyncio.Lock:
        return self._locks.setdefault(conversation_id, asyncio.Lock())

    # ------------------------------------------------------------------ Instagram
    async def handle_instagram(self, payload: dict[str, Any]) -> int:
        handled = 0
        for event in parse_webhook(payload):
            acc = self._resolve_account(event.account_ig_id)
            if acc is None:
                log.info("instagram event for unknown account %s: skipped", event.account_ig_id)
                continue
            if acc.mode == "off":
                continue
            if not self.db.mark_event(f"{acc.id}:{event.kind}:{event.mid}"):
                continue  # дубль: Meta повторяет доставку
            handled += 1
            log.info("instagram event: %s (account #%s, %s)", event.kind, acc.id, acc.mode)
            token = _current_account.set(acc.id)
            try:
                if acc.mode == "observe":
                    # Только статистика: кто и когда писал, без текста и без ответов бота.
                    if event.kind in {"message", "echo"}:
                        self.db.log_activity(acc.id, event.client_id,
                                             "client" if event.kind == "message" else "human",
                                             event.timestamp or self.clock())
                    continue
                if event.kind == "message":
                    await self._on_client_message(event)
                elif event.kind == "echo":
                    await self._on_echo(event)
                elif event.kind == "deleted":
                    await self._on_deleted(event)
                elif event.kind == "referral":
                    self._mark_from_ad(self.db.get_or_create_conversation(event.client_id, acc.id))
            finally:
                _current_account.reset(token)
        return handled

    def _mark_from_ad(self, conv: Conversation) -> None:
        # Реклама студии ведёт только на тату-запросы. Личный контакт остаётся личным.
        if conv.scope == "unknown" and not self.db.is_personal_contact(conv.ig_user_id, conv.username, conv.account_id):
            self.db.update_conversation(conv.id, scope="tattoo")

    def _count(self, key: str) -> None:
        day = _utc(self.clock()).strftime("%Y-%m-%d")
        self.db.kv_set(f"{key}:{day}", str(int(self.db.kv_get(f"{key}:{day}", "0") or 0) + 1))

    async def _notify_silent(self, conversation_id: int, reason: str) -> None:
        """Бот промолчал по правилам фильтра: короткое уведомление без текста сообщения, один раз на диалог."""
        key = f"silent_notified:{conversation_id}"
        if self.db.kv_get(key):
            return
        self.db.kv_set(key, "1")
        conv = self.db.get_conversation(conversation_id)
        if not conv:
            return
        await self._tg_send(
            tr("🔕 Сообщение от {who}: бот не отвечает ({reason}). Ответьте в Instagram сами или отдайте диалог боту.",
               who=self._who(conv), reason=esc(tr(reason))),
            {"inline_keyboard": [[{"text": tr("Отдать боту"), "callback_data": f"assign:{conversation_id}"}]]},
        )

    def _leave_to_artist(self, conversation_id: int, scope: str) -> None:
        """Диалог не для бота: забываем его содержимое, бот больше в нём не участвует."""
        self.db.forget_conversation_content(conversation_id)
        self.db.update_conversation(conversation_id, scope=scope)
        self._count("skipped")

    async def _on_client_message(self, ev: IncomingEvent) -> None:
        conv = self.db.get_or_create_conversation(ev.client_id, self._acc_id())
        self.db.log_activity(conv.account_id, ev.client_id, "client", ev.timestamp or self.clock())
        if ev.from_ad:
            self._mark_from_ad(conv)
            conv = self.db.get_conversation(conv.id) or conv
        if self.settings.topic_filter and conv.scope in {"personal", "ignored"}:
            log.info("dialog #%s: skipped, scope=%s (left to the artist)", conv.id, conv.scope)
            return  # личная переписка мастера: ничего не храним и не отвечаем
        ts = ev.timestamp or self.clock()
        self.db.add_message(conv.id, "client", ev.text, mid=ev.mid, attachments=ev.attachments, created_at=ts)
        fields: dict[str, Any] = {"last_client_msg_at": ts, "last_activity_at": ts}
        pause = self.settings.disclosure_pause_hours * 3600
        if conv.llm_history and conv.last_activity_at and ts - conv.last_activity_at > pause:
            fields["needs_disclosure"] = True
        self.db.update_conversation(conv.id, **fields)
        self._schedule(conv.id)

    async def _ingest_images(self, rows) -> None:
        """Картинки загружаются в Files API только в диалогах про тату и только перед ходом модели."""
        if not self.images:
            return
        for r in rows:
            attachments = json.loads(r["attachments"] or "[]")
            changed = False
            for i, a in enumerate(attachments):
                if a.get("type") != "image" or not a.get("url") or "file_id" in a or a.get("failed"):
                    continue
                try:
                    got = await self.images.ingest_ref(a["url"], f"ref_{r['conversation_id']}_{r['id']}_{i}")
                except Exception:
                    log.exception("image ingest failed")
                    got = None
                if got:
                    a["file_id"] = got["file_id"]
                    if got.get("path"):
                        a["path"] = got["path"]
                else:
                    a["failed"] = True
                # Ссылка Meta (CDN) временная, хранить и показывать её нельзя: дальше работаем с копией.
                a.pop("url", None)
                changed = True
            if changed:
                self.db.execute(
                    "UPDATE messages SET attachments = ? WHERE id = ?", (json.dumps(attachments, ensure_ascii=False), r["id"])
                )

    async def _decide_scope(self, conv: Conversation, rows) -> str:
        """Можно ли боту вести этот диалог. Порядок: личные контакты, старая переписка, тема сообщений."""
        username = conv.username
        if not username:
            username = await self.ig.get_username(conv.ig_user_id)
            if username:
                self.db.update_conversation(conv.id, username=username)
        if self.db.is_personal_contact(conv.ig_user_id, username, conv.account_id):
            return "personal"
        old_contact = False
        acc = self.db.get_account(conv.account_id)
        # Аккаунт проверяющего Meta: тестовые переписки до подключения не считаются «старыми контактами».
        if self.settings.skip_existing_contacts and not (acc and acc.is_reviewer):
            # Переписка до запуска бота: бот может ответить, если сообщение про тату, но только черновиком.
            # Сообщения, пришедшие сейчас, тоже лежат в Instagram; старыми считаем те, что раньше запуска.
            old_contact = bool(await self.ig.had_messages_before(conv.ig_user_id, self._launch_at(conv.account_id)))
            if old_contact:
                self.db.update_conversation(conv.id, review_required=True)
        if not self.classifier:
            return "tattoo"
        all_rows = self.db.all(
            "SELECT * FROM messages WHERE conversation_id = ? AND author = 'client' ORDER BY created_at, id", (conv.id,)
        )
        verdict = await self.classifier.classify([self._row_text(r) for r in all_rows][-10:])
        if verdict.cost_usd:
            self.db.record_usage(conv.id, verdict.model or self.classifier.model, verdict.usage.get("input", 0),
                                 verdict.usage.get("output", 0), verdict.usage.get("cache_write", 0),
                                 verdict.usage.get("cache_read", 0), verdict.cost_usd)
        if verdict.topic == "tattoo":
            return "tattoo"
        if verdict.topic == "not_tattoo" or len(all_rows) >= self.settings.classifier_max_unclear:
            return "ignored"
        return "unknown"

    def _schedule(self, conversation_id: int) -> None:
        """Клиенты часто пишут несколькими сообщениями подряд: ждём паузу и отвечаем на всё сразу."""
        gen = self._generation.get(conversation_id, 0) + 1
        self._generation[conversation_id] = gen
        self._spawn(self._debounced(conversation_id, gen))

    async def _debounced(self, conversation_id: int, gen: int) -> None:
        if self.settings.debounce_seconds > 0:
            await asyncio.sleep(self.settings.debounce_seconds)
        if self._generation.get(conversation_id) != gen:
            return
        try:
            await self.process(conversation_id)
        except Exception as e:
            log.exception("processing failed")
            await self.alert(f"Необработанная ошибка в диалоге #{conversation_id}: {esc(e)}")

    async def _on_echo(self, ev: IncomingEvent) -> None:
        acc_id = self._acc_id()
        conv = self.db.find_conversation(ev.client_id, acc_id)
        if conv is None:
            if self.settings.topic_filter:
                # Мастер написала первой: это её переписка. Запоминаем только сам факт, без текста.
                conv = self.db.get_or_create_conversation(ev.client_id, acc_id)
                self.db.update_conversation(conv.id, scope="personal")
                return
            conv = self.db.get_or_create_conversation(ev.client_id, acc_id)
        if self.db.one("SELECT id FROM messages WHERE mid = ? OR echo_mid = ?", (ev.mid, ev.mid)):
            log.info("dialog #%s: own echo (known id)", conv.id)
            return  # наше собственное сообщение, уже сопоставлено
        # Своё эхо узнаём по тексту недавних исходящих бота. По номеру нельзя: эхо может прийти раньше,
        # чем API вернул номер, а при подключении через Facebook-страницу номер эха бывает другим.
        own = self.db.one(
            "SELECT id, mid FROM messages WHERE conversation_id = ? AND author IN ('bot', 'manager') AND echo_mid IS NULL "
            "AND text = ? AND created_at >= ? ORDER BY id LIMIT 1",
            (conv.id, ev.text, self.clock() - 600),
        )
        if own:
            self.db.execute("UPDATE messages SET echo_mid = ?, mid = COALESCE(mid, ?) WHERE id = ?",
                            (ev.mid, ev.mid, own["id"]))
            log.info("dialog #%s: own echo (matched by text)", conv.id)
            return

        if self.settings.topic_filter and conv.scope != "tattoo":
            if conv.scope == "unknown":
                # Мастер ответила сама, пока бот решал: диалог её, бот в него не вмешивается.
                self._leave_to_artist(conv.id, "ignored")
            return  # содержимое личной переписки не сохраняем и в Telegram не пересылаем

        # Сообщение отправлено не нашим приложением: менеджер из Instagram или Business Suite.
        log.info("dialog #%s: manager replied directly, bot paused", conv.id)
        self.db.log_activity(conv.account_id, conv.ig_user_id, "human", ev.timestamp or self.clock())
        if self.learner and ev.text:
            pending = self.db.one(
                "SELECT text FROM drafts WHERE conversation_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
                (conv.id,),
            )
            self.learner.record(conv.id, "replaced" if pending else "manual", ev.text,
                                pending["text"] if pending else None)
        ts = ev.timestamp or self.clock()
        row_id = self.db.add_message(conv.id, "manager", ev.text, mid=ev.mid, attachments=ev.attachments, created_at=ts)
        # Это уже эхо: помечаем, чтобы следующее такое же сообщение не приняли за подтверждение этого.
        self.db.execute("UPDATE messages SET echo_mid = ? WHERE id = ?", (ev.mid, row_id))
        self.db.update_conversation(conv.id, last_activity_at=ts)
        self.db.add_note(conv.id, f"The studio manager wrote to the client: «{ev.text or '[attachment]'}»")
        await self._supersede_drafts(conv.id, "the manager replied to the client directly")
        if conv.status != "manager":
            self.db.update_conversation(conv.id, status="manager")
            await self._tg_send(
                tr("✋ Менеджер ответил клиенту {who} в Instagram. Бот на паузе в этом диалоге.", who=self._who(conv)),
                conversation_buttons(conv.id),
            )

    async def _on_deleted(self, ev: IncomingEvent) -> None:
        row = self.db.one("SELECT * FROM messages WHERE mid = ?", (ev.mid,))
        if not row:
            return
        self.db.execute("DELETE FROM messages WHERE id = ?", (row["id"],))
        file_ids = self._file_ids([row])
        await self._delete_files(file_ids)
        self._delete_media([row])
        self._redact(row["conversation_id"], file_ids, [row["text"]] if row["text"] else [])
        cid = row["conversation_id"]
        # Черновик мог быть ответом на удалённое сообщение: он больше не отправится.
        await self._supersede_drafts(cid, "the client unsent a message")
        conv = self.db.get_conversation(cid)
        log.info("dialog #%s: client unsent a message, deleted from our records", cid)
        if conv:
            await self._tg_send(tr("🗑 {who} удалил сообщение. Мы удалили его у себя, бот его больше не учитывает.",
                                   who=self._who(conv)))

    @staticmethod
    def _media_paths(rows) -> list[str]:
        return [a["path"] for r in rows for a in json.loads(r["attachments"] or "[]") if a.get("path")]

    def _delete_media(self, rows) -> None:
        """Локальные копии фото удаляются вместе с сообщением, диалогом или по сроку хранения."""
        for path in self._media_paths(rows):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                log.exception("could not delete %s", path)

    @staticmethod
    def _file_ids(rows) -> set[str]:
        return {a["file_id"] for r in rows for a in json.loads(r["attachments"] or "[]") if a.get("file_id")}

    async def _delete_files(self, file_ids: set[str]) -> None:
        if not self.images:
            return
        for file_id in file_ids:
            try:
                await self.images.delete(file_id)
            except Exception:
                log.exception("could not delete file %s", file_id)

    def _redact(self, conversation_id: int, file_ids: set[str], texts: list[str]) -> None:
        """Единственное место, где история редактируется: удаление по запросу Meta и срок хранения.
        Блоки thinking после правки API отбрасывает сам (drop_block)."""
        conv = self.db.get_conversation(conversation_id)
        if not conv or (not file_ids and not texts):
            return
        history = conv.llm_history
        for message in history:
            if message["role"] != "user" or not isinstance(message["content"], list):
                continue
            for i, block in enumerate(message["content"]):
                if block.get("type") == "text":
                    for t in texts:
                        block["text"] = block["text"].replace(t, DELETED_PLACEHOLDER)
                elif block.get("type") == "image" and block.get("source", {}).get("file_id") in file_ids:
                    message["content"][i] = {"type": "text", "text": IMAGE_REMOVED_PLACEHOLDER}
        notes = list(conv.pending_notes)
        for t in texts:
            notes = [n.replace(t, DELETED_PLACEHOLDER) for n in notes]
        self.db.update_conversation(conv.id, llm_history=history, pending_notes=notes)

    # ------------------------------------------------------------------ основной ход
    async def process(self, conversation_id: int) -> None:
        conv = self.db.get_conversation(conversation_id)
        if conv is None:
            return
        token = _current_account.set(conv.account_id)
        try:
            await self._process(conversation_id)
        finally:
            _current_account.reset(token)

    async def _process(self, conversation_id: int) -> None:
        async with self._lock(conversation_id):
            conv = self.db.get_conversation(conversation_id)
            if conv is None:
                return
            rows = self.db.unprocessed_client_messages(conversation_id)
            if not rows:
                return
            if self.settings.topic_filter and conv.scope != "tattoo":
                if conv.scope in {"personal", "ignored"}:
                    return
                scope = await self._decide_scope(conv, rows)
                log.info("dialog #%s: topic decision = %s", conversation_id, scope)
                if scope in {"personal", "ignored"}:
                    if scope == "ignored":
                        await self._notify_silent(conversation_id, "сообщение не про тату")
                    self._leave_to_artist(conversation_id, scope)
                    return
                if scope == "unknown":
                    await self._notify_silent(conversation_id, "пока непонятно, про тату ли это")
                    return  # ждём следующих сообщений, пока не станет ясно
                self.db.update_conversation(conversation_id, scope="tattoo")
                conv = self.db.get_conversation(conversation_id) or conv
            ids = [r["id"] for r in rows]
            texts = [r["text"] for r in rows if r["text"]]
            lang = self._language(conversation_id, texts)

            if conv.status == "manager":
                log.info("dialog #%s: bot paused (status=manager), not replying", conversation_id)
                # Бот на паузе. Модель узнает об этих сообщениях, если диалог вернут боту.
                for r in rows:
                    self.db.add_note(conversation_id, f"While the manager handled the chat, the client wrote: «{self._row_text(r)}»")
                self.db.mark_processed(ids)
                return

            await self._supersede_drafts(conversation_id, "the client wrote again before it was approved")
            conv = self.db.get_conversation(conversation_id) or conv  # заметки могли добавиться

            if any(language.wants_human(t) for t in texts):
                log.info("dialog #%s: client asked for a human", conversation_id)
                await self._handoff_on_request(conv, rows, lang)
                return

            await self._ingest_images(rows)
            rows = self.db.unprocessed_client_messages(conversation_id)
            user_content = self._build_user_turn(conv, rows)
            escalated: dict[str, bool] = {"done": False}

            async def execute_tool(name: str, args: dict[str, Any]) -> str:
                if name == "escalate_to_manager":
                    await self.escalate(conversation_id, args.get("reason", ""), args.get("urgency", "normal"))
                    escalated["done"] = True
                    return ("Escalated. Tell the client briefly that a team member will reply here soon. "
                            "Do not promise a specific time.")
                if name == "create_booking_request":
                    await self.create_booking(conversation_id, args)
                    escalated["done"] = True
                    return ("Booking request sent to the manager. Tell the client the manager will contact them "
                            "to confirm the date and the deposit. Do not say the booking is confirmed.")
                raise ValueError(f"Unknown tool {name}")

            try:
                result = await self.agent.respond(conv.llm_history, user_content, execute_tool,
                                                  system=self.system_for(conv.account_id))
            except AgentError as e:
                log.info("dialog #%s: agent failed, template reply", conversation_id)
                await self._on_agent_failure(conv, user_content, ids, lang, e, escalated["done"])
                return

            self.db.append_history(conversation_id, result.new_messages)
            self.db.update_conversation(conversation_id, pending_notes=[])
            self.db.mark_processed(ids)
            await self._record_usage(conversation_id, result)

            # Клиент мог отменить отправку, пока модель готовила ответ: такой ответ не отправляем,
            # а текст удалённого сообщения убираем и из только что дописанной истории.
            gone = [r for r in rows if not self.db.one("SELECT id FROM messages WHERE id = ?", (r["id"],))]
            if gone:
                self._redact(conversation_id, self._file_ids(gone), [r["text"] for r in gone if r["text"]])
                self.db.add_note(conversation_id, "The client unsent their message before your reply was sent, "
                                                  "so your reply was NOT sent.")
                log.info("dialog #%s: client unsent a message during generation, reply dropped", conversation_id)
                return

            fresh = self.db.get_conversation(conversation_id)
            if fresh and fresh.status == "manager" and not escalated["done"]:
                # Пока модель писала, человек ответил сам или забрал диалог: второй ответ клиенту не нужен.
                self.db.add_note(conversation_id, "A manager took over while you were writing, so your reply was NOT sent.")
                log.info("dialog #%s: manager took over during generation, reply dropped", conversation_id)
                return

            reply = result.reply_text
            if not reply and escalated["done"]:
                reply = language.pick(language.HANDOFF_ACK, lang)
            if not reply:
                log.info("dialog #%s: model chose not to reply", conversation_id)
                return
            log.info("dialog #%s: reply ready (%s)", conversation_id, "draft" if self.settings.approval_mode else "send")
            await self.deliver(conversation_id, self._with_disclosure(conv, reply, lang))

    def _row_text(self, row) -> str:
        text = row["text"] or ""
        attachments = json.loads(row["attachments"] or "[]")
        if attachments:
            kinds = ", ".join(a.get("type", "file") for a in attachments)
            text = f"{text} [attachment: {kinds}]".strip()
        return text

    def _language(self, conversation_id: int, texts: list[str]) -> str:
        """Язык для текстов, которые добавляет код. Короткое «human» или «ok» латиницей не меняет язык диалога."""
        current = " ".join(texts)
        lang = language.detect_language(current)
        if lang == "en" and len(current) < 20:
            recent = self.db.all(
                "SELECT text FROM messages WHERE conversation_id = ? AND author = 'client' AND text != '' "
                "ORDER BY created_at DESC, id DESC LIMIT 6", (conversation_id,)
            )
            lang = language.detect_language(" ".join(r["text"] for r in recent)) if recent else lang
        return lang

    def _build_user_turn(self, conv: Conversation, rows) -> list[dict[str, Any]]:
        lines = []
        if conv.pending_notes:
            lines.append("[Notes from the system since your last reply]")
            lines.extend(f"- {n}" for n in conv.pending_notes)
            lines.append("")
        if conv.needs_disclosure:
            lines.append("[Your reply will be sent right after the studio's standard greeting with the AI assistant "
                         "notice. Do not greet the client or introduce yourself: start directly with the answer.]")
            lines.append("")
        received = _utc(rows[-1]["created_at"]).strftime("%A %Y-%m-%d %H:%M UTC")
        lines.append(f"[Client messages, received {received}]")
        content: list[dict[str, Any]] = []
        for r in rows:
            lines.append(self._row_text(r))
            file_ids = [a["file_id"] for a in json.loads(r["attachments"] or "[]") if a.get("file_id")]
            if file_ids:
                # Картинка идёт сразу за своей подписью, чтобы модель понимала, к чему она.
                content.append({"type": "text", "text": "\n".join(lines)})
                content.extend({"type": "image", "source": {"type": "file", "file_id": f}} for f in file_ids)
                lines = []
        if lines:
            content.append({"type": "text", "text": "\n".join(lines)})
        return content

    def _with_disclosure(self, conv: Conversation, reply: str, lang: str) -> str:
        fresh = self.db.get_conversation(conv.id) or conv
        if fresh.needs_disclosure:
            return f"{language.pick(language.DISCLOSURES, lang)}\n\n{reply}"
        return reply

    async def _handoff_on_request(self, conv: Conversation, rows, lang: str) -> None:
        for r in rows:
            self.db.add_note(conv.id, f"The client wrote: «{self._row_text(r)}» and asked for a human, so the chat was handed to the manager.")
        self.db.mark_processed([r["id"] for r in rows])
        await self.escalate(conv.id, tr("Клиент попросил живого человека"), "normal")
        await self.send_to_client(conv.id, self._with_disclosure(conv, language.pick(language.HANDOFF_ACK, lang), lang))

    async def _on_agent_failure(self, conv, user_content, ids, lang, error: AgentError, already_escalated: bool) -> None:
        log.error("agent failure in conversation %s: %s", conv.id, error)
        # История остаётся корректной: ход клиента и пометка об ошибке, без незавершённых tool_use.
        self.db.append_history(
            conv.id,
            [
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": [{"type": "text", "text": FAILURE_PLACEHOLDER}]},
            ],
        )
        self.db.update_conversation(conv.id, pending_notes=[])
        self.db.mark_processed(ids)
        if error.cost_usd:
            self.db.record_usage(conv.id, self.settings.claude_model, error.usage.get("input", 0),
                                 error.usage.get("output", 0), error.usage.get("cache_write", 0),
                                 error.usage.get("cache_read", 0), error.cost_usd)
        await self.alert(f"Claude API: {esc(error)} (диалог #{conv.id}). Клиенту отправлен шаблон.")
        if not already_escalated:
            await self.escalate(conv.id, f"Техническая ошибка бота: {error}", "high")
        # Шаблон уходит сразу, даже в режиме одобрения: клиент не должен ждать.
        await self.send_to_client(conv.id, self._with_disclosure(conv, language.pick(language.FAILURE_REPLY, lang), lang))

    # ------------------------------------------------------------------ эскалация и запись
    def _who(self, conv: Conversation) -> str:
        return f"@{esc(conv.username)}" if conv.username else f"IG {esc(conv.ig_user_id)}"

    def _transcript(self, conversation_id: int, limit: int = 8) -> str:
        label = {"client": "👤", "bot": "🤖", "manager": "🧑‍🎨"}
        lines = [f"{label.get(r['author'], '?')} {esc(self._row_text(r))[:400]}" for r in self.db.recent_messages(conversation_id, limit)]
        return "\n".join(lines)

    async def escalate(self, conversation_id: int, reason: str, urgency: str) -> None:
        conv = self.db.get_conversation(conversation_id)
        assert conv
        self.db.update_conversation(conversation_id, status="manager")
        day = _utc(self.clock()).strftime("%Y-%m-%d")
        self.db.kv_set(f"escalations:{day}", str(int(self.db.kv_get(f"escalations:{day}", "0") or 0) + 1))
        text = (
            tr("🔔 <b>Нужен менеджер</b> ({urgency})", urgency=tr(URGENCY_LABEL.get(urgency, urgency))) + "\n"
            + tr("Клиент: {who}, диалог #{id}", who=self._who(conv), id=conv.id) + "\n"
            + tr("Причина: {reason}", reason=esc(reason)) + f"\n\n{self._transcript(conversation_id)}"
        )
        await self._tg_send(text, conversation_buttons(conversation_id))

    async def create_booking(self, conversation_id: int, data: dict[str, Any]) -> None:
        conv = self.db.get_conversation(conversation_id)
        assert conv
        refs = [p for p in self._media_paths(self.db.all(
            "SELECT attachments FROM messages WHERE conversation_id = ? AND author = 'client' ORDER BY created_at, id",
            (conversation_id,))) if os.path.exists(p)][-10:]
        self.db.execute(
            "INSERT INTO bookings(conversation_id, data, created_at) VALUES (?, ?, ?)",
            (conversation_id, json.dumps(data, ensure_ascii=False), self.clock()),
        )
        self.db.update_conversation(conversation_id, status="manager")
        fields = [
            ("Идея", "idea"), ("Размер", "size"), ("Место", "placement"), ("Стиль", "style"),
            ("Референсы", "references"), ("Даты", "preferred_dates"), ("Имя", "client_name"), ("Заметки", "notes"),
        ]
        body = "\n".join(f"<b>{tr(label)}:</b> {esc(data.get(key, 'unknown'))}" for label, key in fields)
        text = (tr("📝 <b>Заявка на запись</b>") + "\n" + tr("Клиент: {who}, диалог #{id}", who=self._who(conv), id=conv.id)
                + f"\n\n{body}")
        if refs:
            text += "\n\n" + tr("📎 Фото-референсы клиента: {n} (ниже)", n=len(refs))
        await self._tg_send(text, conversation_buttons(conversation_id, with_confirm=True))
        if refs:
            try:
                await self.tg.send_photos(refs, tr("Референсы для заявки, диалог #{id}", id=conv.id))
            except Exception:
                log.exception("dialog #%s: reference photos not sent to telegram", conversation_id)

    # ------------------------------------------------------------------ доставка
    async def deliver(self, conversation_id: int, text: str) -> None:
        conv = self.db.get_conversation(conversation_id)
        assert conv
        if self._review_drafts(conv.account_id) or conv.review_required:
            cur = self.db.execute(
                "INSERT INTO drafts(conversation_id, text, created_at) VALUES (?, ?, ?)",
                (conversation_id, text, self.clock()),
            )
            draft_id = int(cur.lastrowid)
            card = (
                tr("📨 <b>Черновик ответа</b> для {who}, диалог #{id}", who=self._who(conv), id=conversation_id)
                + f"\n\n{self._transcript(conversation_id, 4)}\n\n" + tr("<b>Бот предлагает:</b>") + f"\n{esc(text)}"
            )
            msg_id = await self._tg_send(card, draft_buttons(draft_id))
            self.db.execute("UPDATE drafts SET tg_message_id = ? WHERE id = ?", (msg_id, draft_id))
            self.db.update_conversation(conversation_id, needs_disclosure=False)
            return
        if await self.send_to_client(conversation_id, text):
            self.db.update_conversation(conversation_id, needs_disclosure=False)

    def _review_drafts(self, account_id: int) -> bool:
        """Черновики на проверку в Telegram или ответ сразу: настройка студии, иначе APPROVAL_MODE."""
        acc = self.db.get_account(account_id)
        if acc and acc.review_drafts is not None:
            return acc.review_drafts
        return self.settings.approval_mode

    async def panel_action(self, conversation_id: int, action: str, obj_id: int) -> str:
        """Те же действия, что у кнопок в Telegram, но из панели: в контексте аккаунта этого диалога."""
        conv = self.db.get_conversation(conversation_id)
        assert conv
        token = _current_account.set(conv.account_id)
        try:
            return await self._run_action(action, obj_id, tr("Сотрудник (панель)"))
        finally:
            _current_account.reset(token)

    def window_open(self, conv: Conversation) -> bool:
        """Прошло ли меньше 24 часов с последнего сообщения клиента (правило Meta)."""
        return bool(conv.last_client_msg_at) and \
            self.clock() - conv.last_client_msg_at <= self.settings.reply_window_hours * 3600

    async def send_as_manager(self, conversation_id: int, text: str) -> str:
        """Ответ сотрудника из панели («Диалоги»). Возвращает "" или код ошибки: empty, closed, failed.
        Действует так же, как ответ менеджера из Instagram: бот в этом диалоге встаёт на паузу."""
        text = text.strip()
        conv = self.db.get_conversation(conversation_id)
        if not text or conv is None:
            return "empty"
        if not self.window_open(conv):
            return "closed"
        was_paused = conv.status == "manager"
        # Пауза до отправки: если бот как раз готовит ответ, он его не отправит.
        self.db.update_conversation(conv.id, status="manager")
        token = _current_account.set(conv.account_id)
        try:
            pending = self.db.one(
                "SELECT text FROM drafts WHERE conversation_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1", (conv.id,))
            if not await self.send_to_client(conv.id, text, author="human", stored_as="manager"):
                if not was_paused:
                    self.db.update_conversation(conv.id, status="bot")
                return "failed"
            if self.learner:
                self.learner.record(conv.id, "replaced" if pending else "manual", text, pending["text"] if pending else None)
            self.db.add_note(conv.id, f"The studio manager wrote to the client: «{text}»")
            await self._supersede_drafts(conv.id, "the manager replied to the client directly")
            if not was_paused:
                await self._tg_send(
                    tr("✋ Менеджер ответил клиенту {who} из панели. Бот на паузе в этом диалоге.", who=self._who(conv)),
                    conversation_buttons(conv.id))
            return ""
        finally:
            _current_account.reset(token)

    async def send_to_client(self, conversation_id: int, text: str, author: str = "bot", stored_as: str = "bot") -> bool:
        conv = self.db.get_conversation(conversation_id)
        assert conv
        now = self.clock()
        if not self.window_open(conv):
            await self.alert(f"Окно 24 ч для {self._who(conv)} закрыто, сообщение не отправлено. Бот не пишет первым.")
            return False
        try:
            for chunk in split_text(text):
                row_id = self.db.add_message(conversation_id, stored_as, chunk, created_at=now, processed=True)
                try:
                    mid = await self.ig.send_text(conv.ig_user_id, chunk)
                except Exception:
                    # Не доставлено: не показываем в переписке то, чего клиент не получал.
                    self.db.execute("DELETE FROM messages WHERE id = ?", (row_id,))
                    raise
                self.db.log_activity(conv.account_id, conv.ig_user_id, author, now)
                if mid:
                    self.db.execute("UPDATE messages SET mid = ? WHERE id = ? AND mid IS NULL", (mid, row_id))
        except Exception as e:
            log.exception("instagram send failed")
            await self.alert(f"Не удалось отправить сообщение {self._who(conv)} в Instagram: {esc(e)}")
            return False
        self.db.update_conversation(conversation_id, last_activity_at=now, needs_disclosure=False)
        return True

    async def _supersede_drafts(self, conversation_id: int, why: str) -> None:
        drafts = self.db.all("SELECT * FROM drafts WHERE conversation_id = ? AND status = 'pending'", (conversation_id,))
        for d in drafts:
            self.db.execute("UPDATE drafts SET status = 'superseded' WHERE id = ?", (d["id"],))
            self.db.add_note(conversation_id, f"Your previous reply was NOT sent to the client ({why}).")
            if d["tg_message_id"]:
                await self._safe(self.tg.edit_markup(d["tg_message_id"], None))

    # ------------------------------------------------------------------ Telegram
    async def handle_telegram(self, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        if (message.get("text") or "").strip().split("@")[0] == "/chatid":
            # Помогает узнать TELEGRAM_CHAT_ID при настройке. Ничего, кроме id самого чата, не раскрывает.
            chat_id = (message.get("chat") or {}).get("id")
            if chat_id is not None:
                await self._safe(self.tg.send_to(chat_id, f"ID этого чата: {chat_id}"))
            return
        if "callback_query" in update:
            await self._on_callback(update["callback_query"])
        elif "message" in update:
            await self._on_tg_message(update["message"])

    def _from_our_chat(self, chat: dict[str, Any] | None) -> bool:
        if not chat:
            return False
        chat_id = str(chat.get("id"))
        return chat_id == str(self.settings.telegram_chat_id) or self.db.account_by_chat(chat_id) is not None

    def _chat_account(self, chat: dict[str, Any] | None) -> int | None:
        """Группа конкретной студии → её аккаунт. Общая группа → None (видит все аккаунты)."""
        chat_id = str((chat or {}).get("id"))
        if chat_id == str(self.settings.telegram_chat_id):
            return None
        acc = self.db.account_by_chat(chat_id)
        return acc.id if acc else None

    def _object_account(self, action: str, obj_id: int) -> int | None:
        if action in {"learn_ok", "learn_no"}:
            row = self.db.one("SELECT account_id FROM learned_rules WHERE id = ?", (obj_id,))
            return row["account_id"] if row else None
        if action in {"send", "edit", "grab"}:
            row = self.db.one("SELECT c.account_id FROM drafts d JOIN conversations c ON c.id = d.conversation_id "
                              "WHERE d.id = ?", (obj_id,))
            return row["account_id"] if row else None
        conv = self.db.get_conversation(obj_id)
        return conv.account_id if conv else None

    async def _on_callback(self, cq: dict[str, Any]) -> None:
        message = cq.get("message") or {}
        if not self._from_our_chat(message.get("chat")):
            return
        user = cq.get("from") or {}
        who = esc(user.get("username") or user.get("first_name") or tr("менеджер"))
        action, _, raw_id = (cq.get("data") or "").partition(":")
        if not raw_id.isdigit():
            return
        obj_id = int(raw_id)
        obj_acc = self._object_account(action, obj_id)
        chat_acc = self._chat_account(message.get("chat"))
        foreign = chat_acc is not None and obj_acc is not None and obj_acc != chat_acc
        token = _current_account.set(chat_acc if foreign else (obj_acc or chat_acc or 1))
        try:
            if foreign:
                answer = tr("Это диалог другой студии")
            else:
                answer = await self._run_action(action, obj_id, who)
            await self._safe(self.tg.answer_callback(cq.get("id", ""), answer))
            if action in {"learn_ok", "learn_no"} and message.get("message_id"):
                await self._safe(self.tg.edit_markup(message["message_id"], None))
                await self._tg_send(f"🧠 {who}: правило #{obj_id} — {esc(answer.lower())}")
        finally:
            _current_account.reset(token)

    async def _run_action(self, action: str, obj_id: int, who: str) -> str:
        if action in {"learn_ok", "learn_no"}:
            if not self.learner:
                return "Обучение выключено"
            return self.learner.decide(obj_id, accept=action == "learn_ok")
        if action == "assign":
            conv = self.db.get_conversation(obj_id)
            if not conv:
                return tr("Диалог не найден")
            self.db.update_conversation(conv.id, scope="tattoo", status="bot", needs_disclosure=True)
            await self._tg_send(tr("🤖 {who} отдал боту диалог с {client}", who=who, client=self._who(conv)))
            self._schedule(conv.id)  # если сообщения клиента ещё не разобраны, бот ответит на них сразу
            return tr("Диалог отдан боту")
        if action in {"take", "return", "confirm"}:
            conv = self.db.get_conversation(obj_id)
            if not conv:
                return tr("Диалог не найден")
            if action == "take":
                self.db.update_conversation(conv.id, status="manager")
                await self._tg_send(tr("🙋 {who} взял диалог с {client}", who=who, client=self._who(conv)))
                return tr("Диалог ваш, бот молчит")
            if action == "return":
                self.db.update_conversation(conv.id, status="bot", needs_disclosure=True)
                self.db.add_note(conv.id, "The manager returned the conversation to you. Continue helping the client.")
                await self._tg_send(tr("🤖 {who} вернул боту диалог с {client}", who=who, client=self._who(conv)))
                return tr("Бот снова отвечает (на следующее сообщение клиента)")
            booking = self.db.one(
                "SELECT id FROM bookings WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (conv.id,)
            )
            if not booking:
                return tr("Заявки нет")
            self.db.execute("UPDATE bookings SET status = 'confirmed' WHERE id = ?", (booking["id"],))
            await self._tg_send(tr("✅ {who} подтвердил запись {client}. Календарь подключим на этапе 7.",
                                   who=who, client=self._who(conv)))
            return tr("Запись подтверждена")

        draft = self.db.one("SELECT * FROM drafts WHERE id = ?", (obj_id,))
        if not draft:
            return tr("Черновик не найден")
        if draft["status"] != "pending":
            return tr("Черновик уже обработан ({status})", status=draft["status"])
        cid = draft["conversation_id"]
        if action == "send":
            ok = await self.send_to_client(cid, draft["text"])
            self.db.execute("UPDATE drafts SET status = ? WHERE id = ?", ("sent" if ok else "expired", obj_id))
            if not ok:
                self.db.add_note(cid, "Your previous reply could not be delivered to the client.")
            await self._safe(self.tg.edit_markup(draft["tg_message_id"], None))
            return tr("Отправлено") if ok else tr("Не отправлено, см. алерт")
        if action == "edit":
            prompt_id = await self._tg_send(
                tr("✏️ Ответьте на это сообщение исправленным текстом для черновика #{id}", id=obj_id), force_reply=True
            )
            self.db.execute(
                "INSERT OR REPLACE INTO tg_pending_edits(tg_prompt_message_id, draft_id) VALUES (?, ?)", (prompt_id, obj_id)
            )
            return tr("Жду исправленный текст")
        if action == "grab":
            self.db.execute("UPDATE drafts SET status = 'discarded' WHERE id = ?", (obj_id,))
            self.db.update_conversation(cid, status="manager")
            self.db.add_note(cid, "Your previous reply was NOT sent: the manager took over the conversation.")
            await self._safe(self.tg.edit_markup(draft["tg_message_id"], None))
            return tr("Диалог ваш, черновик не отправлен")
        return tr("Неизвестное действие")

    async def _on_tg_message(self, message: dict[str, Any]) -> None:
        if not self._from_our_chat(message.get("chat")):
            return
        chat_acc = self._chat_account(message.get("chat"))
        reply_to = message.get("reply_to_message") or {}
        pending = self.db.one(
            "SELECT draft_id FROM tg_pending_edits WHERE tg_prompt_message_id = ?", (reply_to.get("message_id"),)
        )
        acc_id = (self._object_account("edit", pending["draft_id"]) if pending else None) or chat_acc or 1
        if chat_acc is not None and acc_id != chat_acc:
            return
        token = _current_account.set(acc_id)
        try:
            await self._on_tg_message_in_account(message)
        finally:
            _current_account.reset(token)

    async def _on_tg_message_in_account(self, message: dict[str, Any]) -> None:
        command = (message.get("text") or "").strip()
        if command.startswith(("/personal", "/bot", "/forget")):
            await self._on_command(command)
            return
        if command.startswith(("/learn", "/rules", "/unrule")) and self.learner:
            await self._on_learning_command(command)
            return
        reply_to = message.get("reply_to_message") or {}
        pending = self.db.one(
            "SELECT draft_id FROM tg_pending_edits WHERE tg_prompt_message_id = ?", (reply_to.get("message_id"),)
        )
        text = (message.get("text") or "").strip()
        if not pending or not text:
            return
        draft = self.db.one("SELECT * FROM drafts WHERE id = ?", (pending["draft_id"],))
        self.db.execute("DELETE FROM tg_pending_edits WHERE tg_prompt_message_id = ?", (reply_to.get("message_id"),))
        if not draft or draft["status"] != "pending":
            await self._tg_send(tr("Этот черновик уже неактуален, исправление не отправлено."))
            return
        cid = draft["conversation_id"]
        ok = await self.send_to_client(cid, text, author="human")
        self.db.execute("UPDATE drafts SET status = ? WHERE id = ?", ("edited" if ok else "expired", draft["id"]))
        if ok:
            self.db.add_note(cid, f"The manager edited your previous reply before sending. The client actually received: «{text}»")
            if self.learner:
                self.learner.record(cid, "edited", text, draft["text"])
        await self._safe(self.tg.edit_markup(draft["tg_message_id"], None))
        await self._tg_send(tr("✅ Исправленный ответ отправлен") if ok else tr("❌ Не отправлено, см. алерт"))

    async def _on_learning_command(self, command: str) -> None:
        """/learn — разобрать ответы менеджера сейчас; /rules — выученные правила; /unrule N — удалить правило."""
        assert self.learner
        name, _, arg = command.partition(" ")
        name = name.split("@")[0]
        if name == "/learn":
            await self._tg_send("🧠 Разбираю ответы менеджера…")
            self._spawn(self.learner.run(force=True, account_id=self._acc_id()))
        elif name == "/rules":
            await self._tg_send(self.learner.rules_listing(self._acc_id()))
        elif name == "/unrule":
            arg = arg.strip().lstrip("#")
            ok = arg.isdigit() and self.learner.remove(int(arg), self._acc_id())
            await self._tg_send(f"🗑 Правило #{esc(arg)} удалено, бот его больше не применяет." if ok
                                else "Не нашёл такое принятое правило. Список: /rules")

    async def _on_command(self, command: str) -> None:
        """/personal @username: бот никогда не трогает этот контакт.
        /bot @username: отдать боту диалог, который фильтр оставил мастеру (ответит на следующее сообщение)."""
        name, _, arg = command.partition(" ")
        username = arg.strip().lstrip("@").lower()
        name = name.split("@")[0]  # /bot@MyBot в группах
        if not username:
            await self._tg_send("Укажите ник: /personal @username или /bot @username")
            return
        conv_row = self.db.one("SELECT id FROM conversations WHERE account_id = ? AND LOWER(username) = ?",
                               (self._acc_id(), username))
        if conv_row is None and name == "/bot":
            conv_row = await self._find_by_instagram_username(username)
        if name == "/personal":
            self.db.add_personal_contact(f"user:{username}", self._acc_id())
            if conv_row:
                self._leave_to_artist(conv_row["id"], "personal")
            await self._tg_send(f"🔒 @{esc(username)} в личных контактах, бот не будет отвечать и хранить переписку.")
        elif name == "/forget":
            # Клиент попросил удалить его данные: удаляем диалог целиком, с файлами и историей.
            if not conv_row:
                await self._tg_send(f"Диалог с @{esc(username)} не найден, данных нет.")
                return
            await self.forget_conversation(conv_row["id"])
            await self._tg_send(f"🗑 Данные @{esc(username)} удалены: переписка, фото, заявки и история для модели.")
        elif name == "/bot":
            self.db.remove_personal_contact(f"user:{username}", self._acc_id())
            if not conv_row:
                await self._tg_send(f"Диалог с @{esc(username)} не найден. Бот увидит его, когда клиент напишет.")
                return
            self.db.update_conversation(conv_row["id"], scope="tattoo", status="bot", needs_disclosure=True)
            await self._tg_send(f"🤖 Диалог с @{esc(username)} отдан боту, он ответит на следующее сообщение клиента.")

    async def _find_by_instagram_username(self, username: str):
        """У диалогов, оставленных мастеру, ник не хранится: спрашиваем Instagram по каждому такому диалогу."""
        rows = self.db.all(
            "SELECT id, ig_user_id FROM conversations WHERE account_id = ? AND username IS NULL "
            "ORDER BY last_activity_at DESC LIMIT 300", (self._acc_id(),)
        )
        for r in rows:
            name = await self.ig.get_username(r["ig_user_id"])
            if name and name.lower().lstrip("@") == username:
                return r
        return None

    async def forget_conversation(self, conversation_id: int) -> None:
        rows = self.db.all("SELECT attachments FROM messages WHERE conversation_id = ?", (conversation_id,))
        await self._delete_files(self._file_ids(rows))
        self._delete_media(rows)
        self.db.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))

    # ------------------------------------------------------------------ расход и алерты
    async def _record_usage(self, conversation_id: int, result: AgentResult) -> None:
        u = result.usage
        self.db.record_usage(conversation_id, result.model, u.get("input", 0), u.get("output", 0),
                             u.get("cache_write", 0), u.get("cache_read", 0), result.cost_usd)
        await self.check_budget()

    def _month_start(self) -> float:
        now = _utc(self.clock())
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()

    async def check_budget(self) -> None:
        budget = self.settings.monthly_budget_usd
        if budget <= 0:
            return
        spend = self.db.spend_since(self._month_start())
        month = _utc(self.clock()).strftime("%Y-%m")
        for threshold in (80, 50):
            if spend >= budget * threshold / 100:
                key = f"budget_alert:{month}:{threshold}"
                if not self.db.kv_get(key):
                    self.db.kv_set(key, "1")
                    await self.alert(f"Расход Claude API за месяц ${spend:.2f}, это {threshold}%+ бюджета ${budget:.0f}.")
                break

    async def notice(self, text: str) -> None:
        """Обычное служебное сообщение в общую группу (без значка ошибки)."""
        try:
            await self._tg_default.send(text)
        except Exception:
            log.exception("telegram notice failed")

    async def alert(self, text: str) -> None:
        """Технические алерты — всегда в общую группу."""
        try:
            await self._tg_default.send(f"⚠️ {text}")
        except Exception:
            log.exception("telegram alert failed")

    async def _tg_send(self, text: str, markup: dict | None = None, force_reply: bool = False) -> int:
        try:
            return await self.tg.send(text, markup, force_reply=force_reply)
        except Exception:
            log.exception("telegram send failed")
            return 0

    async def _safe(self, coro) -> None:
        try:
            await coro
        except Exception:
            log.exception("telegram call failed")

    # ------------------------------------------------------------------ по расписанию
    async def daily_summary(self) -> None:
        now = self.clock()
        day_start = _utc(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        day = _utc(now).strftime("%Y-%m-%d")
        counts = {r["author"]: r["n"] for r in self.db.all(
            "SELECT author, COUNT(*) AS n FROM messages WHERE created_at >= ? GROUP BY author", (day_start,)
        )}
        dialogs = self.db.one(
            "SELECT COUNT(DISTINCT conversation_id) AS n FROM messages WHERE created_at >= ? AND author = 'client'",
            (day_start,),
        )["n"]
        bookings = self.db.one("SELECT COUNT(*) AS n FROM bookings WHERE created_at >= ?", (day_start,))["n"]
        spend_day = self.db.spend_since(day_start)
        spend_month = self.db.spend_since(self._month_start())
        budget = self.settings.monthly_budget_usd
        pct = f" ({spend_month / budget * 100:.0f}% бюджета)" if budget > 0 else ""
        per_account = []
        for acc in self.db.list_accounts():
            if acc.mode == "off":
                continue
            row = self.db.one(
                "SELECT COUNT(DISTINCT contact_id) AS d, SUM(author = 'client') AS c FROM activity "
                "WHERE account_id = ? AND created_at >= ?", (acc.id, day_start))
            mode = {"bot": "бот", "observe": "статистика"}.get(acc.mode, acc.mode)
            per_account.append(f"• {esc(acc.label)} ({mode}): диалогов {row['d'] or 0}, сообщений клиентов {row['c'] or 0}")
        accounts_block = ("\n\n<b>По аккаунтам</b>\n" + "\n".join(per_account)) if len(per_account) > 1 else ""
        await self._tg_default.send(
            f"📊 <b>{esc(self.settings.bot_name)} · сводка за {day}</b>\n"
            f"Диалогов: {dialogs}\n"
            f"Сообщений: клиентов {counts.get('client', 0)}, бота {counts.get('bot', 0)}, менеджера {counts.get('manager', 0)}\n"
            f"Эскалаций: {self.db.kv_get(f'escalations:{day}', '0')}, заявок на запись: {bookings}\n"
            f"Диалогов не про тату оставлено мастеру: {self.db.kv_get(f'skipped:{day}', '0')}\n"
            f"Расход сегодня: ${spend_day:.2f}\n"
            f"Расход за месяц: ${spend_month:.2f}{pct}{accounts_block}"
        )

    async def check_token(self) -> None:
        """Продлевает долгий токен Instagram и напоминает, если срок подходит к концу."""
        if not (self.db.kv_get("ig_token") or self.settings.ig_access_token):
            return  # Instagram ещё не подключён
        if self.settings.ig_api_mode == "facebook":
            return  # токен страницы Facebook не истекает и не продлевается
        now = self.clock()
        expires_at = float(self.db.kv_get("ig_token_expires_at", "0") or 0)
        last_try = float(self.db.kv_get("ig_token_last_refresh_try", "0") or 0)
        due = not expires_at or expires_at - now < self.settings.token_refresh_days * 86400
        if due and now - last_try > 86400:
            self.db.kv_set("ig_token_last_refresh_try", str(now))
            try:
                token, expires_in = await self.ig.refresh_token()
                self.db.kv_set("ig_token", token)
                self.db.kv_set("ig_token_expires_at", str(now + expires_in))
                expires_at = now + expires_in
                log.info("instagram token refreshed")
            except Exception as e:
                log.exception("token refresh failed")
                await self.alert(f"Не удалось обновить токен Instagram: {esc(e)}")
        if expires_at and expires_at - now < self.settings.token_reminder_days * 86400:
            day = _utc(now).strftime("%Y-%m-%d")
            if self.db.kv_get("ig_token_reminder_day") != day:
                self.db.kv_set("ig_token_reminder_day", day)
                left = max(0, int((expires_at - now) // 86400))
                await self.alert(f"Токен Instagram истекает через {left} дн. Обновите IG_ACCESS_TOKEN.")

    async def purge(self) -> None:
        """Хранение 90 дней: старые диалоги удаляются целиком вместе с историей для модели и файлами."""
        cutoff = self.clock() - self.settings.retention_days * 86400
        old_convs = {r["id"] for r in self.db.all(
            "SELECT id FROM conversations WHERE COALESCE(last_activity_at, created_at) < ?", (cutoff,)
        )}
        old_rows = self.db.all(
            "SELECT conversation_id, attachments FROM messages WHERE created_at < ? OR conversation_id IN "
            "(SELECT id FROM conversations WHERE COALESCE(last_activity_at, created_at) < ?)", (cutoff, cutoff)
        )
        await self._delete_files(self._file_ids(old_rows))
        self._delete_media(old_rows)
        for cid in {r["conversation_id"] for r in old_rows} - old_convs:
            # Активный диалог: старые картинки убираются из истории, иначе запрос сослался бы на удалённый файл.
            self._redact(cid, self._file_ids([r for r in old_rows if r["conversation_id"] == cid]), [])
        self.db.execute("DELETE FROM conversations WHERE COALESCE(last_activity_at, created_at) < ?", (cutoff,))
        self.db.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
        self.db.execute("DELETE FROM learning_examples WHERE created_at < ?", (cutoff,))
        self.db.execute("DELETE FROM processed_events WHERE created_at < ?", (self.clock() - 7 * 86400,))

    async def check_storage(self) -> None:
        """На Railway база должна лежать на подключённом диске, иначе она стирается при каждом деплое:
        пропадают диалоги, расход, а «дата запуска» бота сдвигается и старые клиенты считаются личными."""
        on_railway = bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PUBLIC_DOMAIN"))
        if not on_railway or self.settings.db_path == ":memory:":
            return
        volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "")
        db_path = os.path.abspath(self.settings.db_path)
        if not volume or not db_path.startswith(os.path.abspath(volume).rstrip("/") + "/"):
            await self.alert(
                "База данных НЕ на постоянном диске Railway и стирается при каждом деплое. "
                f"Сейчас DB_PATH={esc(db_path)}, диск: {esc(volume or 'не подключён')}. "
                "Подключите Volume с путём /data и задайте DB_PATH=/data/agent.db."
            )
        if not os.getenv("BOT_LAUNCH_DATE"):
            log.warning("BOT_LAUNCH_DATE не задан: дата запуска берётся из базы (%s)",
                        _utc(self.settings.bot_launch_at).strftime("%Y-%m-%d"))

    async def register_webhooks(self) -> None:
        """При старте: webhook Telegram и подписка аккаунта Instagram. Повторный вызов безопасен."""
        await self.check_storage()
        url = self.settings.public_url
        secret = self.settings.telegram_webhook_secret
        if secret and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
            log.error("TELEGRAM_WEBHOOK_SECRET: допустимы только латинские буквы, цифры, _ и -. "
                      "Telegram не примет webhook, бот не будет получать сообщения из группы.")
        if url and self.settings.telegram_bot_token and secret:
            try:
                await self.tg.set_webhook(f"{url}/webhooks/telegram", self.settings.telegram_webhook_secret)
                log.info("telegram webhook set")
            except Exception:
                log.exception("telegram setWebhook failed")
        if self.settings.telegram_bot_token and self.settings.bot_name:
            name = self.settings.bot_name
            try:
                changed = await self._tg_default.set_profile(
                    name,
                    f"{name}: AI assistant for tattoo studios' Instagram Direct. Sends drafts, booking requests "
                    "and alerts to the studio team.",
                    f"{name}: Instagram Direct assistant for tattoo studios",
                )
                if changed:
                    log.info("telegram bot profile updated: %s", ", ".join(changed))
            except Exception:
                # Telegram ограничивает частоту setMyName; имя не критично для работы.
                log.warning("telegram bot profile not updated", exc_info=True)
        default = self.db.get_account(1)
        if self.settings.ig_access_token or self.db.kv_get("ig_token") or (default and default.page_token):
            try:
                await self._ig_default.subscribe_app(self.settings.ig_subscribe_fields or None)
                log.info("instagram account subscribed to webhooks")
            except Exception as e:
                log.exception("instagram subscribed_apps failed")
                await self.alert(f"Не удалось подписать аккаунт Instagram на webhook: {esc(e)}")
            if default and not default.ig_id and hasattr(self._ig_default, "page_info"):
                # Запоминаем, какой Instagram у аккаунта 1: по нему распределяются события между студиями.
                try:
                    info = await self._ig_default.page_info()
                    if info.get("ig_id") and not self.db.account_by_ig(info["ig_id"]):
                        self.db.update_account(1, page_id=info.get("page_id"), page_name=info.get("page_name"),
                                               ig_id=info["ig_id"], ig_username=info.get("ig_username"))
                except Exception:
                    log.exception("could not read the default page info")
        for acc in self.db.list_accounts():
            if acc.id != 1 and acc.page_token and acc.mode != "off":
                await self.subscribe_account(acc)

    async def disconnect_account(self, acc: Account) -> None:
        """Отключение студии: отписка от webhook, удаление кнопок и всех данных аккаунта. Аккаунт 1 не отключается."""
        if acc.id == 1:
            raise ValueError("account 1 cannot be disconnected")
        token = _current_account.set(acc.id)
        try:
            if acc.page_token:
                if acc.ice_breakers:
                    try:
                        await self.ig.clear_ice_breakers()
                    except Exception:
                        log.warning("account %s: ice breakers not cleared", acc.id, exc_info=True)
                try:
                    await self.ig.unsubscribe_app()
                except Exception:
                    log.warning("account %s: webhook unsubscribe failed", acc.id, exc_info=True)
            for row in self.db.all("SELECT id FROM conversations WHERE account_id = ?", (acc.id,)):
                await self.forget_conversation(row["id"])  # сообщения, фото, черновики, заявки, примеры обучения
        finally:
            _current_account.reset(token)
        self.db.execute("DELETE FROM activity WHERE account_id = ?", (acc.id,))
        self.db.execute("DELETE FROM learned_rules WHERE account_id = ?", (acc.id,))
        self.db.execute("DELETE FROM personal_contacts WHERE key LIKE ?", (f"{acc.id}:%",))
        self.db.execute("DELETE FROM accounts WHERE id = ?", (acc.id,))
        if acc.ig_id:
            self.db.kv_set(f"disconnected_ig:{acc.ig_id}", str(self.clock()))
        log.info("account #%s disconnected, data deleted", acc.id)
        await self.notice(tr("🔌 {label} отключён, данные удалены.", label=esc(acc.label)))

    async def page_overview(self, acc: Account) -> dict[str, Any]:
        token = _current_account.set(acc.id)
        try:
            return await self.ig.page_overview()
        finally:
            _current_account.reset(token)

    async def apply_ice_breakers(self, acc: Account) -> bool:
        """Кнопки быстрых вопросов в Direct студии: включены и бот отвечает — ставим, иначе убираем."""
        token = _current_account.set(acc.id)
        try:
            if acc.ice_breakers and acc.mode == "bot":
                await self.ig.set_ice_breakers(samples.ICE_BREAKERS)
                status = "set"
            else:
                await self.ig.clear_ice_breakers()
                status = "cleared"
            log.info("account #%s: ice breakers %s", acc.id, status)
            self.db.kv_set(f"ice_breakers_status:{acc.id}", json.dumps({"status": status, "at": self.clock()}))
            return True
        except Exception as e:
            log.exception("ice breakers failed for account %s", acc.id)
            self.db.kv_set(f"ice_breakers_status:{acc.id}",
                           json.dumps({"status": "error", "at": self.clock(), "error": str(e)[:300]}))
            await self.alert(f"Не удалось обновить кнопки быстрых вопросов у {esc(acc.label)}: {esc(e)}")
            return False
        finally:
            _current_account.reset(token)

    async def subscribe_account(self, acc: Account) -> bool:
        token = _current_account.set(acc.id)
        try:
            await self.ig.subscribe_app(self.settings.ig_subscribe_fields or None)
            log.info("account #%s subscribed to webhooks", acc.id)
            return True
        except Exception as e:
            log.exception("subscribe failed for account %s", acc.id)
            await self.alert(f"Не удалось подписать {esc(acc.label)} на сообщения: {esc(e)}")
            return False
        finally:
            _current_account.reset(token)

    async def tick(self) -> None:
        """Вызывается раз в минуту планировщиком."""
        now = _utc(self.clock())
        day = now.strftime("%Y-%m-%d")
        if now.hour >= self.settings.summary_hour_utc and self.db.kv_get("summary_day") != day:
            self.db.kv_set("summary_day", day)
            await self.daily_summary()
        if self.db.kv_get("maintenance_day") != day:
            self.db.kv_set("maintenance_day", day)
            await self.purge()
            await self.check_token()
        if self.learner and now.weekday() == 0 and now.hour >= self.settings.summary_hour_utc:
            await self.learner.maybe_weekly(self.clock())  # раз в неделю, в понедельник после сводки
