"""Язык карточек и кнопок Telegram (TELEGRAM_LANG=ru|en).

Английский нужен для видео App Review: проверяющие Meta должны понимать, что происходит в Telegram.
Переводятся карточки и кнопки, которые видит менеджер при работе с диалогами. Сводки, алерты
и служебные команды остаются на русском. Ключ — русский текст, поэтому код читается как раньше.
"""

from __future__ import annotations

LANG = "ru"

EN: dict[str, str] = {
    # кнопки
    "Беру диалог": "Take over",
    "Вернуть боту": "Return to assistant",
    "Подтвердить запись": "Confirm booking",
    "Отправить": "Send",
    "Исправить": "Edit",
    "Забрать диалог": "Take over",
    "Отдать боту": "Hand to assistant",
    # срочность
    "🔴 СРОЧНО": "🔴 URGENT",
    "🟡 обычная": "🟡 normal",
    "⚪ не срочно": "⚪ low",
    # карточки
    "📨 <b>Черновик ответа</b> для {who}, диалог #{id}": "📨 <b>Draft reply</b> to {who}, conversation #{id}",
    "<b>Бот предлагает:</b>": "<b>Assistant suggests:</b>",
    "🔔 <b>Нужен менеджер</b> ({urgency})": "🔔 <b>Manager needed</b> ({urgency})",
    "Клиент: {who}, диалог #{id}": "Client: {who}, conversation #{id}",
    "Причина: {reason}": "Reason: {reason}",
    "Клиент попросил живого человека": "The client asked for a human",
    "📝 <b>Заявка на запись</b>": "📝 <b>Booking request</b>",
    "Идея": "Idea", "Размер": "Size", "Место": "Placement", "Стиль": "Style", "Референсы": "References",
    "Даты": "Dates", "Имя": "Name", "Заметки": "Notes", "референс {n}": "reference {n}",
    "📎 Фото-референсы клиента: {n} (ниже)": "📎 Client's reference photos: {n} (below)",
    "Референсы для заявки, диалог #{id}": "References for the booking request, conversation #{id}",
    "🔕 Сообщение от {who}: бот не отвечает ({reason}). Ответьте в Instagram сами или отдайте диалог боту.":
        "🔕 Message from {who}: the assistant is not replying ({reason}). Reply in Instagram yourself or hand "
        "the conversation to the assistant.",
    "сообщение не про тату": "not about tattoos",
    "пока непонятно, про тату ли это": "not clear yet whether it is about tattoos",
    "✋ Менеджер ответил клиенту {who} в Instagram. Бот на паузе в этом диалоге.":
        "✋ A manager replied to {who} in Instagram. The assistant is paused in this conversation.",
    # действия
    "менеджер": "manager",
    "🤖 {who} отдал боту диалог с {client}": "🤖 {who} handed the conversation with {client} to the assistant",
    "🙋 {who} взял диалог с {client}": "🙋 {who} took over the conversation with {client}",
    "🤖 {who} вернул боту диалог с {client}": "🤖 {who} returned the conversation with {client} to the assistant",
    "✅ {who} подтвердил запись {client}. Календарь подключим на этапе 7.": "✅ {who} confirmed the booking for {client}.",
    "✏️ Ответьте на это сообщение исправленным текстом для черновика #{id}":
        "✏️ Reply to this message with the corrected text for draft #{id}",
    "✅ Исправленный ответ отправлен": "✅ Edited reply sent",
    "❌ Не отправлено, см. алерт": "❌ Not sent, see the alert",
    "Этот черновик уже неактуален, исправление не отправлено.": "This draft is outdated; the edit was not sent.",
    "🗑 {who} удалил сообщение. Мы удалили его у себя, бот его больше не учитывает.":
        "🗑 {who} unsent a message. We deleted it from our records; the assistant no longer uses it.",
    "🔌 {label} отключён, данные удалены.": "🔌 {label} disconnected; its data was deleted.",
    "✋ Менеджер ответил клиенту {who} из панели. Бот на паузе в этом диалоге.":
        "✋ A manager replied to {who} from the dashboard. The assistant is paused in this conversation.",
    "Сотрудник (панель)": "Staff (dashboard)",
    # ответы на нажатие кнопки
    "Это диалог другой студии": "This conversation belongs to another studio",
    "Диалог не найден": "Conversation not found",
    "Диалог отдан боту": "Handed to the assistant",
    "Диалог ваш, бот молчит": "It's yours; the assistant stays silent",
    "Бот снова отвечает (на следующее сообщение клиента)": "The assistant replies again (from the client's next message)",
    "Заявки нет": "No booking request",
    "Запись подтверждена": "Booking confirmed",
    "Черновик не найден": "Draft not found",
    "Черновик уже обработан ({status})": "Draft already handled ({status})",
    "Отправлено": "Sent",
    "Не отправлено, см. алерт": "Not sent, see the alert",
    "Жду исправленный текст": "Waiting for the corrected text",
    "Диалог ваш, черновик не отправлен": "It's yours; the draft was not sent",
    "Неизвестное действие": "Unknown action",
    # подключение страниц
    "🔗 Подключение страниц: обработано {n}, подключено {c}.": "🔗 Pages processed: {n}, connected: {c}.",
}


def tr(text: str, **kw: object) -> str:
    out = EN.get(text, text) if LANG == "en" else text
    return out.format(**kw) if kw else out
