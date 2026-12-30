"""Who is who: one stable name per chat member, used in answers, summaries and stats.

Telegram display names change, repeat and may be missing; anonymous admins all write as the group itself.
A member is known by the id of whoever the message is from (`sender_id`), and shown by the name they asked for
("зови меня …"), else by their current Telegram name."""
from __future__ import annotations

import re
from dataclasses import dataclass

from aiogram.types import Message

NAME_LIMIT = 40
_JUNK = re.compile(r"[\x00-\x1f\u2028-\u202e\u2060-\u206f\[\]<>{}]")


def clean_name(raw: str) -> str:
    return re.sub(r"\s+", " ", _JUNK.sub(" ", raw or "")).strip()[:NAME_LIMIT].strip()


def sender_id(message: Message) -> int | None:
    """Stable id of the author. Anonymous admins and channels share one technical user, so take the chat they post as."""
    if message.sender_chat:
        return message.sender_chat.id
    return message.from_user.id if message.from_user else None


def is_bot_message(message: Message) -> bool:
    """Written by another bot. Anonymous admins also come from a "bot" account, but they are people."""
    return bool(message.from_user and message.from_user.is_bot and message.sender_chat is None)


def reply_target(message: Message) -> int | None:
    r = message.reply_to_message
    return r.message_id if r is not None and r.forum_topic_created is None else None


def forwarded_from(message: Message) -> str:
    """Original author of a forwarded message ("" if it isn't one): their words are not the sender's."""
    o = message.forward_origin
    if o is None:
        return ""
    user, chat = getattr(o, "sender_user", None), getattr(o, "sender_chat", None) or getattr(o, "chat", None)
    raw = user.full_name if user else getattr(o, "sender_user_name", None) or (chat.title if chat else "")
    return clean_name(raw or "") or "неизвестно кого"


@dataclass(frozen=True)
class Member:
    chat_id: int
    user_id: int
    name: str
    username: str | None
    nick: str | None
    seen_at: int


class Roster:
    """Names of one chat's members; people with the same name are told apart by @username (or id)."""

    def __init__(self, members: list[Member]):
        self.members = {m.user_id: m for m in members}
        shown = {m.user_id: m.nick or m.name for m in members}
        same: dict[str, int] = {}
        for name in shown.values():
            same[name.casefold()] = same.get(name.casefold(), 0) + 1
        self.names = {
            uid: name if same[name.casefold()] == 1 else
            f"{name} (@{self.members[uid].username})" if self.members[uid].username else f"{name} #{abs(uid) % 1000:03d}"
            for uid, name in shown.items()
        }

    def name(self, user_id: int | None, fallback: str) -> str:
        return self.names.get(user_id, "") if user_id in self.names else clean_name(fallback) or "Неизвестный"

    def labels(self, ids: set[int]) -> dict[int, str]:
        """{user_id: "{U1}"}: stand-ins for names that must come back letter for letter: the model turns "Vladimir" into
        "Владимир". Plain Russian names go without: the model has to see them to decline them and get the gender right."""
        odd = [uid for uid in sorted(ids & set(self.names)) if not re.fullmatch(r"[А-Яа-яЁё]+(?:[ -][А-Яа-яЁё]+)*", self.names[uid])]
        return {uid: f"{{U{i}}}" for i, uid in enumerate(odd, 1)}

    def fill(self, text: str, labels: dict[int, str]) -> str:
        """Put the names back in place of the labels."""
        names = {label.strip("{}"): self.names[uid] for uid, label in labels.items()}
        return re.sub(r"\{\s*(U\d+)\s*\}|\b(U\d+)\b", lambda m: names.get(m[1] or m[2], "кто-то" if m[1] else m[0]), text)

    def lines(self, ids: set[int] | None = None, limit: int = 60, labels: dict[int, str] | None = None) -> str:
        people = sorted((m for m in self.members.values() if ids is None or m.user_id in ids),
                        key=lambda m: -m.seen_at)[:limit]
        out = []
        for m in people:
            notes = [f"@{m.username}"] if m.username else []
            if m.user_id == m.chat_id and m.nick:
                notes.append(f"пишет анонимно, и Telegram ставит вместо имени название чата «{m.name}»; если так называют "
                             f"человека, речь о том, чьё имя {m.nick}")
            elif m.user_id == m.chat_id:
                notes.append("анонимный админ, пишет от имени чата")
            elif m.nick and m.nick != m.name:
                notes.append(f"в Telegram подписан(а) «{m.name}»")
            label = f"{labels[m.user_id]} = " if labels and m.user_id in labels else ""
            out.append(f"- {label}{self.names[m.user_id]}" + (f" — {', '.join(notes)}" if notes else ""))
        return "\n".join(out)


# ---------------------------------------------------------------- "зови меня …"
_WORD = r"[^\W\d_][\w'’\-]*"
_NAME = rf"(?P<name>{_WORD}(?:\s+{_WORD}){{0,2}})"
_LEAD = r"^\W*(?:(?:пожалуйста|привет|запомни|слушай|кстати|давай|и|а|ну|лучше|просто|я|что)\W+)*"
_END = r"\W*(?:пожалуйста|плиз)?\W*$"
INTRO_RE = re.compile(_LEAD + r"меня\s+зовут\s+(?:просто\s+)?" + _NAME + _END, re.I)
CALL_ME_RE = re.compile(_LEAD + r"(?:зови|зовите|называй|называйте)\s+меня\s+(?:просто\s+)?" + _NAME + _END, re.I)
# … or anything after the name, if it is clearly about remembering: "это Дина, запомни и называй её только так"
_ASKED = r"(?:" + _END + r"|\s*[,.!;:—–-].*(?:запомни|называй|зови|понятно|поняла|ясно).*$)"
_IS = r"(?:это|(?:его|е[её])\s+зовут|(?:зови|называй)\s+(?:его|е[её]))"
CALL_THEM_RE = re.compile(_LEAD + _IS + r"\s+(?:просто\s+)?" + _NAME + _ASKED, re.I | re.S)
MEMBER_IS_RE = re.compile(_LEAD + r"@?(?P<who>\S.{0,60}?)\s*(?:[—–-]\s*|\s)(?:это\s+|зовут\s+)(?:просто\s+)?" + _NAME + _ASKED,
                          re.I | re.S)
FORGET_RE = re.compile(_LEAD + r"забудь\s+(?:мо[её]\s+имя|как\s+меня\s+зовут)" + _END, re.I)
_NOT_NAMES = {"как", "когда", "если", "так", "потом", "на", "не", "по", "в", "к", "с", "обратно", "снова", "ещё", "еще",
              "что", "кто", "никак", "просто", "все", "всё", "вот", "тут", "там", "это", "правда", "ложь", "бред",
              "хорошо", "плохо", "он", "она", "они", "мы", "вы", "ты", "я", "сюда", "туда", "завтра", "сегодня"}


def _pick(pattern: re.Pattern[str], text: str, *, capital: bool = False) -> str | None:
    m = pattern.match(text or "")
    if not m or "?" in text[:m.end("name") + 2]:  # "это Дина?" asks, "это Дина, понятно?" tells
        return None
    name = clean_name(m["name"])
    words = name.split()
    if capital and not name[0].isupper():
        return None  # "меня зовут гулять", "это смешно"
    if words[0].casefold() in _NOT_NAMES or (len(words) > 1 and not all(w[0].isupper() for w in words)):
        return None  # "зови меня когда закончишь"
    return name[0].upper() + name[1:]


def own_name(text: str, *, to_bot: bool) -> str | None:
    """The name someone introduces themselves by; "" = forget it; None = the text isn't about that."""
    if to_bot and FORGET_RE.match(text or ""):
        return ""
    return _pick(INTRO_RE, text, capital=not to_bot) or (_pick(CALL_ME_RE, text) if to_bot else None)


def their_name(text: str) -> str | None:
    """"это Саша" / "его зовут Саша" said in reply to that person's message."""
    return _pick(CALL_THEM_RE, text, capital=True)


def named_member(text: str, members: list[Member]) -> tuple[Member, str] | None:
    """"Ночная Сова это Дина": the member called so in the chat and the name to use from now on."""
    name, m = _pick(MEMBER_IS_RE, text, capital=True), MEMBER_IS_RE.match(text or "")
    if not name or not m:
        return None
    who = clean_name(m["who"]).strip("«»\"'").casefold()
    found = [x for x in members if who in {k.casefold() for k in (x.name, x.nick, x.username) if k}]
    return (found[0], name) if len(found) == 1 else None
