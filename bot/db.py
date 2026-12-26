from __future__ import annotations

import random
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .people import Member, clean_name

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id    INTEGER PRIMARY KEY,
    title      TEXT    NOT NULL DEFAULT '',
    type       TEXT    NOT NULL DEFAULT '',
    username   TEXT,
    status     TEXT    NOT NULL DEFAULT 'member',
    enabled    INTEGER NOT NULL DEFAULT 0,
    transcribe INTEGER NOT NULL DEFAULT 1,
    answer     INTEGER NOT NULL DEFAULT 1,
    download   INTEGER NOT NULL DEFAULT 1,
    daily_summary INTEGER NOT NULL DEFAULT 0,
    delete_links INTEGER NOT NULL DEFAULT 1,
    weekly_summary INTEGER NOT NULL DEFAULT 0,
    voice_replies INTEGER NOT NULL DEFAULT 1,
    chatty INTEGER NOT NULL DEFAULT 1,
    added_by   INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id    INTEGER,
    author     TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    text       TEXT    NOT NULL,
    date       INTEGER NOT NULL,
    reply_to   INTEGER,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS members (
    chat_id   INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    name      TEXT    NOT NULL,
    username  TEXT,
    nick      TEXT,
    grudge    INTEGER NOT NULL DEFAULT 0,
    grudge_at INTEGER NOT NULL DEFAULT 0,
    seen_at   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, message_id);
CREATE TABLE IF NOT EXISTS usage (
    day           TEXT    NOT NULL,
    chat_id       INTEGER NOT NULL,
    stt_count     INTEGER NOT NULL DEFAULT 0,
    stt_seconds   REAL    NOT NULL DEFAULT 0,
    llm_requests  INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    images        INTEGER NOT NULL DEFAULT 0,
    videos        INTEGER NOT NULL DEFAULT 0,
    tts_count     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, chat_id)
);
"""

ACTIVE_STATUSES = ("creator", "administrator", "member", "restricted")
CHAT_FLAGS = ("enabled", "transcribe", "answer", "download", "daily_summary", "delete_links", "weekly_summary",
              "voice_replies", "chatty")
ANONYMOUS_ADMIN = 1087968824  # Telegram's technical user behind every anonymous admin
SERVICE_USERS = (ANONYMOUS_ADMIN, 136817688, 777000)  # … behind channels: many authors under one id
HISTORY_KEEP = 20000  # per chat, hard cap
HISTORY_DAYS = 8  # enough for weekly summaries and stats


@dataclass(frozen=True)
class ChatRow:
    chat_id: int
    title: str
    type: str
    username: str | None
    status: str
    enabled: bool
    transcribe: bool
    answer: bool
    download: bool
    daily_summary: bool
    added_by: int | None
    delete_links: bool = True
    weekly_summary: bool = False
    voice_replies: bool = True
    chatty: bool = True  # may write unprompted

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def is_admin(self) -> bool:
        return self.status in ("administrator", "creator")


@dataclass(frozen=True)
class StoredMessage:
    chat_id: int
    message_id: int
    user_id: int | None
    author: str
    kind: str
    text: str
    date: int
    reply_to: int | None = None


@dataclass(frozen=True)
class UsageTotals:
    stt_count: int
    stt_seconds: float
    llm_requests: int
    input_tokens: int
    output_tokens: int
    images: int = 0
    videos: int = 0
    tts_count: int = 0


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(chats)")}
        for col, default in (("download", 1), ("daily_summary", 0), ("delete_links", 1), ("weekly_summary", 0),
                             ("voice_replies", 1), ("chatty", 1)):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE chats ADD COLUMN {col} INTEGER NOT NULL DEFAULT {default}")
        usage_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(usage)")}
        for col in ("images", "videos", "tts_count"):
            if col not in usage_cols:
                self._conn.execute(f"ALTER TABLE usage ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        if "reply_to" not in {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)")}:
            self._conn.execute("ALTER TABLE messages ADD COLUMN reply_to INTEGER")
            # First start with members: anonymous admins get the group's own id, and everyone seen so far is remembered.
            self._conn.execute("UPDATE messages SET user_id=chat_id WHERE user_id=?", (ANONYMOUS_ADMIN,))
            for r in self._conn.execute(
                "SELECT chat_id, user_id, author, MAX(date) AS seen FROM messages WHERE user_id IS NOT NULL "
                f"AND kind NOT IN ('bot', 'summary') AND author != 'Бот' AND user_id NOT IN ({','.join('?' * 3)}) "
                "GROUP BY chat_id, user_id", SERVICE_USERS,
            ).fetchall():
                self.remember_member(r["chat_id"], r["user_id"], r["author"], None, r["seen"])

    def close(self) -> None:
        self._conn.close()

    # ---------- settings ----------
    def get_setting(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def delete_setting(self, key: str) -> None:
        self._conn.execute("DELETE FROM settings WHERE key=?", (key,))

    # ---------- chats ----------
    @staticmethod
    def _chat(row: sqlite3.Row | None) -> ChatRow | None:
        if row is None:
            return None
        return ChatRow(
            chat_id=row["chat_id"],
            title=row["title"],
            type=row["type"],
            username=row["username"],
            status=row["status"],
            enabled=bool(row["enabled"]),
            transcribe=bool(row["transcribe"]),
            answer=bool(row["answer"]),
            download=bool(row["download"]),
            daily_summary=bool(row["daily_summary"]),
            delete_links=bool(row["delete_links"]),
            weekly_summary=bool(row["weekly_summary"]),
            voice_replies=bool(row["voice_replies"]),
            chatty=bool(row["chatty"]),
            added_by=row["added_by"],
        )

    def get_chat(self, chat_id: int) -> ChatRow | None:
        return self._chat(self._conn.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone())

    def list_chats(self, active_only: bool = True) -> list[ChatRow]:
        sql = "SELECT * FROM chats"
        params: tuple = ()
        if active_only:
            sql += f" WHERE status IN ({','.join('?' * len(ACTIVE_STATUSES))})"
            params = ACTIVE_STATUSES
        sql += " ORDER BY enabled DESC, title COLLATE NOCASE"
        return [self._chat(r) for r in self._conn.execute(sql, params).fetchall()]  # type: ignore[misc]

    def upsert_chat(
        self,
        chat_id: int,
        title: str,
        type_: str,
        username: str | None,
        status: str | None = None,
        added_by: int | None = None,
    ) -> ChatRow:
        now = int(time.time())
        self._conn.execute(
            """
            INSERT INTO chats(chat_id, title, type, username, status, added_by, created_at, updated_at)
            VALUES(?, ?, ?, ?, COALESCE(?, 'member'), ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title,
                type=excluded.type,
                username=excluded.username,
                status=COALESCE(?, chats.status),
                added_by=COALESCE(?, chats.added_by),
                updated_at=excluded.updated_at
            """,
            (chat_id, title, type_, username, status, added_by, now, now, status, added_by),
        )
        row = self.get_chat(chat_id)
        assert row is not None
        return row

    def set_status(self, chat_id: int, status: str) -> None:
        self._conn.execute(
            "UPDATE chats SET status=?, updated_at=? WHERE chat_id=?", (status, int(time.time()), chat_id)
        )

    def set_flag(self, chat_id: int, flag: str, value: bool) -> None:
        if flag not in CHAT_FLAGS:
            raise ValueError(flag)
        self._conn.execute(
            f"UPDATE chats SET {flag}=?, updated_at=? WHERE chat_id=?", (int(value), int(time.time()), chat_id)
        )

    def migrate_chat(self, old_id: int, new_id: int) -> None:
        """Group -> supergroup upgrade changes the chat id; carry settings and history over."""
        if old_id == new_id:
            return
        old = self.get_chat(old_id)
        if old is None:
            return
        with self._conn:
            self._conn.execute("BEGIN")
            if self.get_chat(new_id) is None:
                self._conn.execute("UPDATE chats SET chat_id=? WHERE chat_id=?", (new_id, old_id))
            else:
                self._conn.execute(
                    "UPDATE chats SET enabled=?, transcribe=?, answer=?, download=?, daily_summary=?, delete_links=?, "
                    "weekly_summary=?, voice_replies=?, chatty=? WHERE chat_id=?",
                    (int(old.enabled), int(old.transcribe), int(old.answer), int(old.download),
                     int(old.daily_summary), int(old.delete_links), int(old.weekly_summary),
                     int(old.voice_replies), int(old.chatty), new_id),
                )
                self._conn.execute("DELETE FROM chats WHERE chat_id=?", (old_id,))
            self._conn.execute("UPDATE OR IGNORE messages SET chat_id=? WHERE chat_id=?", (new_id, old_id))
            self._conn.execute("DELETE FROM messages WHERE chat_id=?", (old_id,))
            self._conn.execute("UPDATE OR IGNORE members SET chat_id=?, user_id=CASE user_id WHEN ? THEN ? ELSE user_id END "
                               "WHERE chat_id=?", (new_id, old_id, new_id, old_id))
            self._conn.execute("DELETE FROM members WHERE chat_id=?", (old_id,))

    # ---------- members ----------
    def remember_member(self, chat_id: int, user_id: int, name: str, username: str | None,
                        seen_at: int | None = None) -> None:
        """Keep the member's current Telegram name; the name they asked for (`nick`) is never overwritten."""
        self._conn.execute(
            "INSERT INTO members(chat_id, user_id, name, username, seen_at) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id, user_id) DO UPDATE SET name=excluded.name, username=excluded.username, "
            "seen_at=MAX(members.seen_at, excluded.seen_at)",
            (chat_id, user_id, clean_name(name) or username or f"id{user_id}", username, seen_at or int(time.time())),
        )

    def members(self, chat_id: int) -> list[Member]:
        rows = self._conn.execute("SELECT * FROM members WHERE chat_id=? ORDER BY seen_at DESC", (chat_id,)).fetchall()
        return [Member(**dict(r)) for r in rows]

    def member(self, chat_id: int, user_id: int) -> Member | None:
        r = self._conn.execute("SELECT * FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)).fetchone()
        return Member(**dict(r)) if r else None

    def find_members(self, query: str) -> list[Member]:
        """Members of any chat by name, asked-for name, @username or id: exact matches first, else partial ones."""
        q = query.strip().lstrip("@").casefold()
        if not q:
            return []
        people = [Member(**dict(r)) for r in self._conn.execute("SELECT * FROM members ORDER BY seen_at DESC")]
        keys = [(m, [k.casefold() for k in (m.name, m.nick, m.username, str(m.user_id)) if k]) for m in people]
        return [m for m, ks in keys if q in ks] or [m for m, ks in keys if any(q in k for k in ks)]

    def set_nick(self, chat_id: int, user_id: int, nick: str | None) -> None:
        self._conn.execute("UPDATE members SET nick=? WHERE chat_id=? AND user_id=?", (nick or None, chat_id, user_id))

    def set_grudge(self, chat_id: int, user_id: int, level: int) -> None:
        self._conn.execute("UPDATE members SET grudge=?, grudge_at=? WHERE chat_id=? AND user_id=?",
                           (level, int(time.time()), chat_id, user_id))

    # ---------- message history ----------
    def add_message(
        self,
        chat_id: int,
        message_id: int,
        user_id: int | None,
        author: str,
        kind: str,
        text: str,
        date: int | None = None,
        reply_to: int | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO messages(chat_id, message_id, user_id, author, kind, text, date, reply_to) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id, message_id) DO UPDATE SET text=excluded.text, kind=excluded.kind",
            (chat_id, message_id, user_id, author, kind, text, date or int(time.time()), reply_to),
        )
        if random.random() < 0.05:
            self._prune(chat_id)

    def _prune(self, chat_id: int) -> None:
        self._conn.execute(
            "DELETE FROM messages WHERE chat_id=? AND date < ?",
            (chat_id, int(time.time()) - HISTORY_DAYS * 86400),
        )
        self._conn.execute(
            "DELETE FROM messages WHERE chat_id=? AND message_id < ("
            "  SELECT COALESCE(MIN(message_id), 0) FROM ("
            "    SELECT message_id FROM messages WHERE chat_id=? ORDER BY message_id DESC LIMIT ?"
            "  )"
            ")",
            (chat_id, chat_id, HISTORY_KEEP),
        )

    def get_message(self, chat_id: int, message_id: int) -> StoredMessage | None:
        row = self._conn.execute(
            "SELECT * FROM messages WHERE chat_id=? AND message_id=?", (chat_id, message_id)
        ).fetchone()
        return StoredMessage(**dict(row)) if row else None

    def recent_messages(self, chat_id: int, limit: int, before_message_id: int | None = None) -> list[StoredMessage]:
        if before_message_id is None:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE chat_id=? ORDER BY message_id DESC LIMIT ?", (chat_id, limit)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE chat_id=? AND message_id<? ORDER BY message_id DESC LIMIT ?",
                (chat_id, before_message_id, limit),
            ).fetchall()
        return [StoredMessage(**dict(r)) for r in reversed(rows)]

    def find_authors(self, query: str, limit: int = 8) -> list[tuple[int, str, int]]:
        """People seen in chats whose name contains `query` (or whose id is `query`): (user_id, name, messages)."""
        rows = self._conn.execute(
            "SELECT user_id, author, COUNT(*) AS n, MAX(message_id) AS last FROM messages "
            "WHERE user_id IS NOT NULL AND kind NOT IN ('bot', 'summary') GROUP BY user_id ORDER BY n DESC"
        ).fetchall()
        q = query.strip().casefold()
        found = [(r["user_id"], r["author"], r["n"]) for r in rows
                 if q and (q in r["author"].casefold() or q == str(r["user_id"]))]
        return found[:limit]

    def messages_since(self, chat_id: int, since_ts: int, limit: int = HISTORY_KEEP) -> list[StoredMessage]:
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE chat_id=? AND date>=? ORDER BY message_id DESC LIMIT ?",
            (chat_id, since_ts, limit),
        ).fetchall()
        return [StoredMessage(**dict(r)) for r in reversed(rows)]

    def count_messages(self, chat_id: int) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0]

    def clear_history(self, chat_id: int) -> None:
        """Forget the conversation and old grudges; names stay."""
        self._conn.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        self._conn.execute("UPDATE members SET grudge=0 WHERE chat_id=?", (chat_id,))

    # ---------- usage ----------
    def add_usage(
        self,
        chat_id: int,
        *,
        stt_count: int = 0,
        stt_seconds: float = 0.0,
        llm_requests: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        images: int = 0,
        videos: int = 0,
        tts_count: int = 0,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO usage(day, chat_id, stt_count, stt_seconds, llm_requests, input_tokens, output_tokens, images,
                              videos, tts_count)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, chat_id) DO UPDATE SET
                stt_count=stt_count+excluded.stt_count,
                stt_seconds=stt_seconds+excluded.stt_seconds,
                llm_requests=llm_requests+excluded.llm_requests,
                input_tokens=input_tokens+excluded.input_tokens,
                output_tokens=output_tokens+excluded.output_tokens,
                images=images+excluded.images,
                videos=videos+excluded.videos,
                tts_count=tts_count+excluded.tts_count
            """,
            (_today(), chat_id, stt_count, stt_seconds, llm_requests, input_tokens, output_tokens, images, videos,
             tts_count),
        )

    def images_today(self, chat_id: int) -> int:
        row = self._conn.execute("SELECT images FROM usage WHERE day=? AND chat_id=?", (_today(), chat_id)).fetchone()
        return int(row[0]) if row else 0

    def videos_today(self, chat_id: int) -> int:
        row = self._conn.execute("SELECT videos FROM usage WHERE day=? AND chat_id=?", (_today(), chat_id)).fetchone()
        return int(row[0]) if row else 0

    def chat_usage_since(self, chat_id: int, day: str) -> UsageTotals:
        """One chat's usage from `day` (YYYY-MM-DD, UTC) on."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(stt_count),0), COALESCE(SUM(stt_seconds),0), COALESCE(SUM(llm_requests),0), "
            "COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COALESCE(SUM(images),0), "
            "COALESCE(SUM(videos),0), COALESCE(SUM(tts_count),0) FROM usage WHERE chat_id=? AND day>=?",
            (chat_id, day),
        ).fetchone()
        return UsageTotals(int(row[0]), float(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5]),
                           int(row[6]), int(row[7]))

    def usage_totals(self, day: str | None = None) -> UsageTotals:
        sql = (
            "SELECT COALESCE(SUM(stt_count),0), COALESCE(SUM(stt_seconds),0), COALESCE(SUM(llm_requests),0), "
            "COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COALESCE(SUM(images),0), "
            "COALESCE(SUM(videos),0), COALESCE(SUM(tts_count),0) FROM usage"
        )
        params: tuple = ()
        if day == "today":
            sql += " WHERE day=?"
            params = (_today(),)
        row = self._conn.execute(sql, params).fetchone()
        return UsageTotals(int(row[0]), float(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5]),
                           int(row[6]), int(row[7]))
