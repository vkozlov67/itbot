"""The bot as a person in the chat: takes offence and forgives, joins conversations, sometimes starts one.

The model marks its own reply with a hidden tag when it was insulted or made peace; the tag is cut off and kept as
a per-member grudge that fades by itself. Unprompted messages are rationed per chat, and the model may stay silent."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from .apis import APIError
from .app import App, thread_id
from .db import ChatRow
from .people import Roster
from .textutil import md_to_html

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- mood
GRUDGE_MAX = 3
GRUDGE_FADE = 6 * 3600  # seconds to cool down by one level
MARKS_RE = re.compile(r"\s*\[\[\s*(обида|мир|молчу)\s*(?::\s*([^\[\]]*))?\]\]\s*", re.I)
MOODS = {
    1: "Ты слегка обижена на {name}: недавно от этого человека прилетела грубость. Это чувствуется: язвишь, дуешься, тепла нет, но на вопросы отвечаешь.",
    2: "Ты обижена на {name}: тебя оскорбляли. Отвечай холодно и колко, припоминай, за что обижена, и дай понять, что ждёшь извинений.",
    3: "Ты сильно обижена на {name}: тебя оскорбляли не раз. Отвечай одной ледяной фразой; на болтовню можешь отказаться "
       "отвечать, пока не извинятся. На серьёзный вопрос всё же ответь — сухо.",
}
MARKS_NOTE = ("\nСлужебные метки (их никто не видит, не упоминай их). Если в последнем сообщении собеседник всерьёз "
              "оскорбил именно тебя — добавь в самом конце ответа [[обида: его обидные слова дословно]]. Если ты обижена, а собеседник извинился "
              "и ты приняла извинения, пусть и ворча, — добавь [[мир]]. Подколы, шутки, критика ответа обычные вопросы и ругань не в твой адрес — не обида.")


def grudge(app: App, chat_id: int, user_id: int | None) -> int:
    m = app.db.member(chat_id, user_id) if user_id is not None else None
    if m is None or not m.grudge:
        return 0
    return max(0, m.grudge - int(time.time() - m.grudge_at) // GRUDGE_FADE)


def mood_note(app: App, chat_id: int, user_id: int | None, name: str) -> str:
    level = grudge(app, chat_id, user_id)
    return MARKS_NOTE + (("\n" + MOODS[level].format(name=name)) if level else "")


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def settle(app: App, chat_id: int, user_id: int | None, text: str, said: str) -> str:
    """Take the hidden tags out of a reply and remember what they mean. An insult counts only if its words really
    are in what the person `said`: the model sometimes takes offence at "how are you"."""
    found = [(kind.lower(), quote) for kind, quote in MARKS_RE.findall(text or "")]
    marks = {kind for kind, quote in found if kind != "обида" or (_plain(quote) and _plain(quote) in _plain(said))}
    if user_id is not None and marks & {"обида", "мир"}:
        level = min(GRUDGE_MAX, grudge(app, chat_id, user_id) + 1) if "обида" in marks else 0
        app.db.set_grudge(chat_id, user_id, level)
        log.info("grudge in %s against %s: %d", chat_id, user_id, level)
    return MARKS_RE.sub(" ", text or "").strip() if found else (text or "")


# ---------------------------------------------------------------- unprompted messages
CHIME_CHANCE = 0.12  # per message of a lively conversation
CHIME_AFTER = 8  # people's messages since the bot last spoke
CHIME_WINDOW = 2 * 3600  # … all within this many seconds
CHIME_DELAY = (4.0, 20.0)  # seconds, as if reading and typing
GAP_SPOKE, GAP_SILENT = 90 * 60, 20 * 60
SPOKEN_PER_DAY, TRIES_PER_DAY = 5, 12
NAMED_PER_DAY = 30  # tries when the bot was mentioned by name
OPENER_CHANCE = 1 / 90  # per scheduler tick (a minute), so the moment is never the same
OPENER_SILENCE = (4 * 3600, 30 * 3600)
MAX_LENGTH = 400

CHIME_NOTE = """
Сейчас тебя никто не звал: ты просто читаешь чат и можешь вставить реплику, как любой участник. Напиши одну короткую живую фразу по теме последних сообщений: подкол, шутку, своё мнение, неожиданный факт, вопрос к конкретному человеку. Цепляйся за конкретную деталь, а не за тему вообще. Не предлагай помощь, не здоровайся, не подводи итог, не объясняй, почему пишешь.
Обычно тебе есть что вставить. Но если люди всерьёз ссорятся, разговор тяжёлый (болезнь, горе) или выходит только банальность — ответь ровно [[молчу]]."""
NAMED_NOTE = """
Тебя не звали, но в последнем сообщении упомянули по имени. Если уместно — отреагируй одной короткой живой фразой; если говорят не о тебе или реакция не нужна — ответь ровно [[молчу]]."""
OPENER_NOTE = """
В чате давно тихо, и ты решила написать первой. Напиши одно короткое живое сообщение, как написал бы участник: вернись к чему-то из переписки (чем кончилась история, что решили) или спроси что-то конкретное, что этим людям интересно. Не здоровайся со всеми, не пиши «что-то вы притихли» и «как дела», не выдумывай, что с тобой случилось. Не трогай болезни, деньги и личную жизнь людей.
Если ничего хорошего не приходит в голову — ответь ровно [[молчу]]."""


def _state(app: App, chat_id: int) -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        state = json.loads(app.db.get_setting(f"social:{chat_id}") or "{}")
    except ValueError:
        state = {}
    if state.get("day") != today:
        state = {"day": today, "tries": 0, "spoken": 0, "named": 0, "next": state.get("next", 0)}
    return state


def _save(app: App, chat_id: int, state: dict) -> None:
    app.db.set_setting(f"social:{chat_id}", json.dumps(state))


async def _think(app: App, row: ChatRow, note: str) -> str:
    """What the bot would say now, or "" to stay silent."""
    from .chat import PERSONA, _history_block, _tz  # lazy: chat imports this module

    roster = Roster(app.db.members(row.chat_id))
    history = app.db.recent_messages(row.chat_id, app.cfg.context_messages)
    system = PERSONA.format(name=app.me.first_name, place=f"групповой чат «{row.title}»", tz=app.cfg.timezone,
                            now=datetime.now(_tz(app)).strftime("%d.%m.%Y %H:%M"))
    if people := roster.lines({m.user_id for m in history if m.user_id is not None}):
        system += f"Участники чата:\n{people}\n"
    sore = [roster.names[uid] for uid in roster.members if grudge(app, row.chat_id, uid)]
    if sore:
        system += f"Ты сейчас в обиде на: {', '.join(sore)}.\n"
    items = [{"role": "system", "content": system + note},
             {"role": "user", "content": "Чат сейчас («А → Б» — А отвечает Б, «Ты» — твои реплики):\n"
                                         + _history_block(app, history)}]
    async with app.sem:
        result = await app.xai.respond(app.chat_model(), items, search=False, effort="low")
    app.db.add_usage(row.chat_id, llm_requests=1, input_tokens=result.input_tokens, output_tokens=result.output_tokens)
    if not result.text or re.search(r"\[\[|\bмолчу\b", result.text, re.I) or len(result.text) > MAX_LENGTH:
        return ""
    return result.text.strip()


async def _say(bot: Bot, app: App, row: ChatRow, note: str, thread: int | None = None) -> bool:
    from .chat import _alert_if_account_problem

    try:
        text = await _think(app, row, note)
        if not text:
            return False
        sent = await bot.send_message(row.chat_id, md_to_html(text), parse_mode="HTML", message_thread_id=thread)
    except APIError as exc:
        log.warning("unprompted message in %s failed: %s", row.chat_id, exc)
        alert = _alert_if_account_problem(bot, app, exc)
        if alert:
            await alert
        return False
    except TelegramAPIError as exc:
        log.warning("unprompted message in %s not sent: %s", row.chat_id, exc)
        return False
    app.db.add_message(row.chat_id, sent.message_id, app.me.id, "Бот", "bot", text, int(sent.date.timestamp()))
    log.info("wrote unprompted in %s: %.80r", row.chat_id, text)
    return True


async def maybe_chime(bot: Bot, app: App, message: Message) -> None:
    """Called for every group message that isn't meant for the bot."""
    from .chat import mentions_me

    text = message.text or message.caption or ""
    chat_id = message.chat.id
    if len(text) < 2 or text.startswith("/") or message.is_automatic_forward:
        return
    now = time.time()
    state = _state(app, chat_id)
    named = mentions_me(text, app.me)
    if named:
        if state["named"] >= NAMED_PER_DAY:
            return
        state["named"] += 1
    else:
        if now < state["next"] or state["tries"] >= TRIES_PER_DAY or state["spoken"] >= SPOKEN_PER_DAY:
            return
        recent = app.db.recent_messages(chat_id, CHIME_AFTER)
        if (len(recent) < CHIME_AFTER or any(m.kind in ("bot", "summary") for m in recent)
                or recent[0].date < now - CHIME_WINDOW or len({m.user_id for m in recent}) < 2
                or random.random() >= CHIME_CHANCE):
            return
        state["tries"] += 1
    state["next"] = now + GAP_SILENT  # reserved before the slow part: messages are handled in parallel
    _save(app, chat_id, state)
    await asyncio.sleep(random.uniform(*CHIME_DELAY))
    row = app.db.get_chat(chat_id)
    last = app.db.recent_messages(chat_id, 1)
    if row is None or not (row.enabled and row.answer and row.chatty) or (last and last[0].kind == "bot"):
        return
    if await _say(bot, app, row, NAMED_NOTE if named else CHIME_NOTE, thread_id(message)):
        state = _state(app, chat_id)
        state["next"] = time.time() + GAP_SPOKE
        state["spoken"] += 0 if named else 1
        _save(app, chat_id, state)


def _usually_awake(app: App, chat_id: int, now: float) -> bool:
    """People wrote at this hour on at least 3 of the last days (no need to know the chat's time zone)."""
    hour = datetime.fromtimestamp(now, timezone.utc).hour
    stamps = [datetime.fromtimestamp(m.date, timezone.utc) for m in app.db.messages_since(chat_id, int(now) - 8 * 86400)
              if m.kind not in ("bot", "summary")]
    return len({d.date() for d in stamps if d.hour == hour}) >= 3


async def opener_tick(bot: Bot, app: App) -> None:
    """Once a minute: maybe break a long silence, at most once a day per chat and never twice in a row."""
    now = time.time()
    for row in app.db.list_chats():
        if not (row.enabled and row.answer and row.chatty) or random.random() >= OPENER_CHANCE:
            continue
        recent = [m for m in app.db.recent_messages(row.chat_id, 5) if m.kind != "summary"]
        if not recent or recent[-1].kind == "bot":
            continue
        if not OPENER_SILENCE[0] <= now - recent[-1].date <= OPENER_SILENCE[1]:
            continue
        state = _state(app, row.chat_id)
        if state.get("opened") or state["spoken"] >= SPOKEN_PER_DAY or not _usually_awake(app, row.chat_id, now):
            continue
        state["opened"] = True  # mark first: one try a day even if the model stays silent
        _save(app, row.chat_id, state)
        if await _say(bot, app, row, OPENER_NOTE):
            state["spoken"] += 1
            state["next"] = time.time() + GAP_SPOKE
            _save(app, row.chat_id, state)
