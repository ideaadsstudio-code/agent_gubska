"""Telegram Bot API: карточки для менеджера, кнопки, алерты."""

from __future__ import annotations

import html
import logging
import os
import json
from typing import Any

import httpx2 as httpx

from .tg_i18n import tr

log = logging.getLogger(__name__)


def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def kb(*rows: list[tuple[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def conversation_buttons(conversation_id: int, with_confirm: bool = False) -> dict[str, Any]:
    row = [(tr("Беру диалог"), f"take:{conversation_id}"), (tr("Вернуть боту"), f"return:{conversation_id}")]
    rows = [row]
    if with_confirm:
        rows.append([(tr("Подтвердить запись"), f"confirm:{conversation_id}")])
    return kb(*rows)


def draft_buttons(draft_id: int) -> dict[str, Any]:
    return kb([(tr("Отправить"), f"send:{draft_id}"), (tr("Исправить"), f"edit:{draft_id}"),
               (tr("Забрать диалог"), f"grab:{draft_id}")])


class TelegramClient:
    def __init__(self, bot_token: str, chat_id: str, http: httpx.AsyncClient | None = None):
        self.base = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = chat_id
        self.http = http or httpx.AsyncClient(timeout=20.0)

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self.http.post(f"{self.base}/{method}", json=payload)
        data = resp.json()
        if not data.get("ok"):
            log.error("telegram %s failed: %s", method, data)
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data.get("result") or {}

    async def send(self, text: str, reply_markup: dict | None = None, force_reply: bool = False) -> int:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if force_reply:
            payload["reply_markup"] = {"force_reply": True, "selective": True}
        result = await self._call("sendMessage", payload)
        return int(result.get("message_id", 0))

    async def send_photos(self, paths: list[str], caption: str = "") -> None:
        """Фото-референсы клиента в группу студии: сами файлы, а не временные ссылки Meta (до 10 за раз)."""
        paths = paths[:10]
        if not paths:
            return
        files = {f"p{i}": (os.path.basename(p), open(p, "rb").read()) for i, p in enumerate(paths)}
        if len(paths) == 1:
            data = {"chat_id": str(self.chat_id), "photo": "attach://p0", "caption": caption[:1024]}
            method = "sendPhoto"
        else:
            media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(paths))]
            if caption:
                media[0]["caption"] = caption[:1024]
            data = {"chat_id": str(self.chat_id), "media": json.dumps(media)}
            method = "sendMediaGroup"
        resp = await self.http.post(f"{self.base}/{method}", data=data, files=files)
        body = resp.json()
        if not body.get("ok"):
            log.error("telegram %s failed: %s", method, body)
            raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")

    async def send_to(self, chat_id: int | str, text: str) -> None:
        """Ответ в произвольный чат: нужен только для /chatid, пока TELEGRAM_CHAT_ID ещё не задан."""
        await self._call("sendMessage", {"chat_id": chat_id, "text": text[:4096]})

    async def set_webhook(self, url: str, secret: str) -> None:
        await self._call("setWebhook", {
            "url": url,
            "secret_token": secret,
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
        })

    async def set_profile(self, name: str, description: str, short_description: str) -> list[str]:
        """Имя и описание бота в Telegram. Меняет только то, что отличается. Возвращает изменённые поля."""
        changed = []
        if (await self._call("getMyName", {})).get("name") != name:
            await self._call("setMyName", {"name": name})
            changed.append("name")
        if (await self._call("getMyDescription", {})).get("description") != description:
            await self._call("setMyDescription", {"description": description})
            changed.append("description")
        if (await self._call("getMyShortDescription", {})).get("short_description") != short_description:
            await self._call("setMyShortDescription", {"short_description": short_description})
            changed.append("short_description")
        return changed

    async def edit_markup(self, message_id: int, reply_markup: dict | None) -> None:
        await self._call(
            "editMessageReplyMarkup",
            {"chat_id": self.chat_id, "message_id": message_id, "reply_markup": reply_markup or {"inline_keyboard": []}},
        )

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        await self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})
