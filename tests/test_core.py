import asyncio
import datetime as dt
from pathlib import Path

import httpx
import pytest
from aiogram.types import Audio, Chat, Message, MessageEntity, User, Voice

from bot.chat import addressed, kind_of, speech_of, transcript_messages
from bot.db import Database
from bot.textutil import md_to_html, split_text
from bot.apis import APIError, OpenAITranscriber, XAIClient, to_chat_messages
from bot.downloader import _classify, cookie_domains, find_links, looks_like_cookies

ME = User(id=999, is_bot=True, first_name="ItBot", username="it_test_bot")
ALICE = User(id=1, is_bot=False, first_name="Alice")
GROUP = Chat(id=-100500, type="supergroup", title="Team")
NOW = dt.datetime(2026, 11, 13, 12, 0, tzinfo=dt.timezone.utc)


def msg(text=None, *, mid=10, entities=None, reply=None, voice=None, caption=None):
    return Message(
        message_id=mid, date=NOW, chat=GROUP, from_user=ALICE, text=text, entities=entities,
        reply_to_message=reply, voice=voice, caption=caption,
    )


# ---------------- formatting
def test_md_to_html_basic():
    out = md_to_html("**Жирный** и *курсив*, `a<b>` и [ссылка](https://x.ai/?a=1&b=2)\n- пункт\n# Заголовок")
    assert "<b>Жирный</b>" in out
    assert "<i>курсив</i>" in out
    assert "<code>a&lt;b&gt;</code>" in out
    assert '<a href="https://x.ai/?a=1&amp;b=2">ссылка</a>' in out
    assert "• пункт" in out
    assert "<b>Заголовок</b>" in out


def test_md_to_html_escapes_and_code_block():
    out = md_to_html("1 < 2 & 3 > 2\n```python\nif a < b:\n    print('**x**')\n```")
    assert "1 &lt; 2 &amp; 3 &gt; 2" in out
    assert "<pre>if a &lt; b:\n    print('**x**')</pre>" in out


def test_md_to_html_no_false_italic():
    assert md_to_html("2 * 3 * 4") == "2 * 3 * 4"
    assert md_to_html("snake_case_name") == "snake_case_name"


def test_split_text():
    text = ("абзац " * 200 + "\n\n") * 5
    parts = split_text(text, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "".join(parts).replace(" ", "").replace("\n", "") == text.replace(" ", "").replace("\n", "")
    assert split_text("") == []


def test_transcript_messages():
    assert transcript_messages("привет", 3) == ["<blockquote expandable>привет</blockquote>"]
    assert transcript_messages("a < b", 0) == ["<blockquote expandable>a &lt; b</blockquote>"]
    long = transcript_messages("слово " * 1000, 125)
    assert len(long) == 2 and all(p.startswith("<blockquote expandable>") for p in long)
    assert transcript_messages("(речь не распознана)", 1) == ["<blockquote><i>речь не распознана</i></blockquote>"]


# ---------------- addressing
def test_addressed_mention():
    text = "@it_test_bot сколько будет 2+2?"
    m = msg(text, entities=[MessageEntity(type="mention", offset=0, length=12)])
    assert addressed(m, ME) == (True, "сколько будет 2+2?")


def test_addressed_other_mention_ignored():
    m = msg("@someone hi", entities=[MessageEntity(type="mention", offset=0, length=8)])
    assert addressed(m, ME) == (False, "")


def test_addressed_commands():
    assert addressed(msg("/ask что такое RAG"), ME) == (True, "что такое RAG")
    assert addressed(msg("/ask@it_test_bot тест"), ME) == (True, "тест")
    assert addressed(msg("/ask@other_bot тест"), ME) == (False, "")
    assert addressed(msg("/start"), ME) == (False, "")


def test_addressed_reply_to_bot():
    bot_msg = Message(message_id=5, date=NOW, chat=GROUP, from_user=ME, text="ответ")
    assert addressed(msg("а почему?", reply=bot_msg), ME) == (True, "а почему?")
    other = Message(message_id=5, date=NOW, chat=GROUP, from_user=ALICE, text="x")
    assert addressed(msg("а почему?", reply=other), ME) == (False, "")


def test_kind_of():
    v = Voice(file_id="f", file_unique_id="u", duration=3)
    assert kind_of(msg(voice=v)) == "voice"
    assert kind_of(msg("hi")) == "text"
    song = Audio(file_id="a", file_unique_id="a", duration=200, file_name="song.mp3", mime_type="audio/mpeg")
    m = Message(message_id=1, date=NOW, chat=GROUP, from_user=ALICE, audio=song)
    assert kind_of(m) == "audio" and speech_of(m) is None
    assert speech_of(msg(voice=v))[0] == "voice"


# ---------------- database
def test_db_chats_and_migration(tmp_path: Path):
    db = Database(tmp_path / "t.sqlite3")
    row = db.upsert_chat(-1, "Old", "group", None, status="administrator", added_by=1)
    assert not row.enabled and row.transcribe and row.answer and row.is_admin
    db.set_flag(-1, "enabled", True)
    db.add_message(-1, 1, 1, "Alice", "text", "hello")
    db.migrate_chat(-1, -1001)
    assert db.get_chat(-1) is None
    new = db.get_chat(-1001)
    assert new and new.enabled and new.title == "Old"
    assert db.recent_messages(-1001, 10)[0].text == "hello"
    db.upsert_chat(-1001, "New", "supergroup", "team", status=None)
    assert db.get_chat(-1001).status == "administrator"
    db.set_status(-1001, "left")
    assert db.list_chats() == []
    assert len(db.list_chats(active_only=False)) == 1


def test_db_history_and_usage(tmp_path: Path, monkeypatch):
    import time
    import bot.db as dbmod
    monkeypatch.setattr(dbmod, "HISTORY_KEEP", 300)
    db = Database(tmp_path / "t.sqlite3")
    now = int(time.time())
    db.add_message(-5, 0, 1, "A", "text", "old", date=now - 4 * 86400)
    for i in range(1, 400):
        db.add_message(-5, i, 1, "A", "text", f"m{i}", date=now - 3600)
    db._prune(-5)
    assert db.count_messages(-5) == 300 and db.get_message(-5, 0) is None
    assert len(db.messages_since(-5, now - 7200)) == 300 and db.messages_since(-5, now) == []
    recent = db.recent_messages(-5, 3, before_message_id=399)
    assert [m.text for m in recent] == ["m396", "m397", "m398"]
    db.add_usage(-5, stt_count=1, stt_seconds=10.5)
    db.add_usage(-5, llm_requests=1, input_tokens=100, output_tokens=50)
    t = db.usage_totals("today")
    assert (t.stt_count, t.stt_seconds, t.llm_requests, t.input_tokens, t.output_tokens) == (1, 10.5, 1, 100, 50)
    db.set_setting("owner_id", "42")
    assert db.get_setting("owner_id") == "42"


# ---------------- API clients (mocked HTTP)
def _mock(client, handler, base):
    client._http = httpx.AsyncClient(base_url=base, headers={"Authorization": "Bearer k"},
                                     transport=httpx.MockTransport(handler))
    return client


def test_openai_transcribe_multipart():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen["path"] = request.url.path
        seen["body"] = body
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"text": "привет мир", "languages": [{"code": "ru"}]})

    async def run(lang):
        c = _mock(OpenAITranscriber("k", "https://api.openai.com/v1", "gpt-transcribe"), handler,
                  "https://api.openai.com/v1")
        t = await c.transcribe(b"OggS....", "voice.ogg", "audio/ogg", lang)
        await c.close()
        return t

    t = asyncio.run(run(""))
    assert (t.text, t.language) == ("привет мир", "ru")
    assert seen["path"] == "/v1/audio/transcriptions" and seen["auth"] == "Bearer k"
    assert b'name="model"\r\n\r\ngpt-transcribe' in seen["body"]
    assert b'filename="voice.ogg"' in seen["body"] and b"languages" not in seen["body"]
    asyncio.run(run("ru"))
    assert b'name="languages[]"\r\n\r\nru' in seen["body"]


def test_openai_rejects_unknown_extension():
    async def run():
        c = OpenAITranscriber("k", "https://api.openai.com/v1", "gpt-transcribe")
        try:
            await c.transcribe(b"x", "file.xyz", "application/octet-stream")
        finally:
            await c.close()

    with pytest.raises(APIError):
        asyncio.run(run())


def test_api_error_account_problem():
    assert APIError("OpenAI", 401, "bad key").account_problem
    assert APIError("xAI", 429, "You exceeded your current quota").account_problem
    assert not APIError("xAI", 500, "oops").account_problem


def test_xai_chat_retries_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "Ответ"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        })

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    async def run():
        c = _mock(XAIClient("k", "https://api.x.ai/v1"), handler, "https://api.x.ai/v1")
        r = await c.chat("grok-4.3", [{"role": "user", "content": "hi"}])
        await c.close()
        return r

    r = asyncio.run(run())
    assert (r.text, r.input_tokens, r.output_tokens, calls["n"]) == ("Ответ", 10, 3, 2)


def test_xai_respond_with_search_and_sources():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.read())
        return httpx.Response(200, json={
            "status": "completed",
            "output": [
                {"type": "reasoning"},
                {"type": "web_search_call", "id": "ws_1"},
                {"type": "message", "role": "assistant", "content": [{
                    "type": "output_text", "text": "Главное за сегодня: ...",
                    "annotations": [{"type": "url_citation", "url": "https://www.reuters.com/a", "title": "1"},
                                    {"type": "url_citation", "url": "https://apnews.com/b", "title": "2"}],
                }]},
            ],
            "usage": {"input_tokens": 1200, "output_tokens": 80,
                      "server_side_tool_usage_details": {"web_search_calls": 2, "x_search_calls": 1}},
        })

    async def run():
        c = _mock(XAIClient("k", "https://api.x.ai/v1"), handler, "https://api.x.ai/v1")
        r = await c.respond("grok-4.3", [{"role": "user", "content": "погугли новости США"}])
        await c.close()
        return r

    r = asyncio.run(run())
    assert seen["path"] == "/v1/responses"
    assert [t["type"] for t in seen["body"]["tools"]] == ["web_search", "x_search"]
    assert seen["body"]["store"] is False and seen["body"]["include"] == ["no_inline_citations"]
    assert r.text == "Главное за сегодня: ..." and (r.input_tokens, r.output_tokens) == (1200, 80)
    assert [s.url for s in r.sources] == ["https://www.reuters.com/a", "https://apnews.com/b"]
    assert r.searches == 3


def test_to_chat_messages():
    items = [{"role": "system", "content": "sys"},
             {"role": "user", "content": [{"type": "input_text", "text": "q"},
                                          {"type": "input_image", "image_url": "data:x", "detail": "high"}]}]
    out = to_chat_messages(items)
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[1]["content"] == [{"type": "text", "text": "q"},
                                 {"type": "image_url", "image_url": {"url": "data:x", "detail": "high"}}]


# ---------------- link detection
def _links(text):
    import re
    ents = [MessageEntity(type="url", offset=m.start(), length=m.end() - m.start())
            for m in re.finditer(r"\S+\.\S+/\S*", text)]
    return [(l.service, l.url) for l in find_links(msg(text, entities=ents))]


def test_find_links_services():
    assert _links("смотри https://www.instagram.com/reel/Chunk8-jurw/?igsh=abc") == [
        ("Instagram", "https://www.instagram.com/reel/Chunk8-jurw/?igsh=abc")]
    assert _links("instagram.com/p/BQ0eAlwhDrw/")[0][0] == "Instagram"
    assert _links("https://vt.tiktok.com/ZSabc123/")[0][0] == "TikTok"
    assert _links("https://youtube.com/shorts/sSM9J5YH_60")[0][0] == "YouTube"
    assert _links("https://x.com/user/status/1575560063510810624")[0][0] == "X"
    assert _links("https://vk.com/clip30014565_456240946")[0][0] == "VK"
    assert _links("https://www.facebook.com/reel/1195289147628387")[0][0] == "Facebook"
    assert _links("https://pin.it/abc123")[0][0] == "Pinterest"


def test_find_links_ignores_non_post_links():
    assert _links("https://www.instagram.com/someprofile/") == []
    assert _links("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == []
    assert _links("https://example.com/video/1") == []
    assert _links("https://x.com/elonmusk") == []


def test_find_links_text_link_and_limit():
    m = msg("тут", entities=[MessageEntity(type="text_link", offset=0, length=3,
                                           url="https://instagram.com/reel/AAA/")])
    assert [l.service for l in find_links(m)] == ["Instagram"]
    many = " ".join(f"https://instagram.com/reel/A{i}/" for i in range(6))
    assert len(_links(many)) == 3


def test_download_error_classification():
    assert _classify("There is no video in this post") == "no_media"
    assert _classify("Sign in to confirm you're not a bot") == "auth"
    assert _classify("Your IP address is blocked from accessing this post") == "blocked"
    assert _classify("Account authentication is required. Use --cookies") == "auth"
    assert _classify("something weird") == "failed"


def test_cookies_helpers(tmp_path):
    data = (b"# Netscape HTTP Cookie File\n"
            b".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tabc\n"
            b"#HttpOnly_.www.tiktok.com\tTRUE\t/\tTRUE\t0\tsid\tx\n")
    assert looks_like_cookies(data) and not looks_like_cookies(b"hello world")
    p = tmp_path / "cookies.txt"
    p.write_bytes(data)
    assert cookie_domains(p) == ["instagram.com", "tiktok.com"]


def test_instagram_photo_extractor_keeps_photos():
    from bot.downloader import _instagram_with_photos

    ie = _instagram_with_photos()()
    photo = {"pk": "3486035930417337302", "image_versions2": {"candidates": [
        {"url": "https://cdn.example/small.jpg?x=1", "width": 320, "height": 320},
        {"url": "https://cdn.example/big.jpg?x=1", "width": 1080, "height": 1350},
    ]}}
    info = ie._extract_product_media(photo)
    assert [f["format_id"] for f in info["formats"]] == ["image"]
    assert info["formats"][0]["url"] == "https://cdn.example/big.jpg?x=1" and info["formats"][0]["ext"] == "jpg"
    assert ie.ie_key() == "Instagram"
    video = {"pk": "1", "video_versions": [{"url": "https://cdn.example/v.mp4", "width": 720, "height": 1280, "type": 101}]}
    vformats = ie._extract_product_media(video)["formats"]
    assert vformats and all(f.get("format_id") != "image" for f in vformats)


# ---------------- Threads + post captions
def test_threads_links_and_page_parsing():
    import json
    from bot.downloader import _threads_media, _threads_post
    m = msg("https://www.threads.net/@zuck/post/DfNR0zhEdWv?x=1 и https://www.threads.com/@zuck",
            entities=[MessageEntity(type="url", offset=0, length=50)])
    assert [l.service for l in find_links(m)] == ["Threads"]
    for url, service in [("https://www.threads.com/share/BAI6MGSd3d", "Threads"),
                         ("https://www.instagram.com/share/reel/BAaBcD123/", "Instagram"),
                         ("https://www.instagram.com/share/BAaBcD123", "Instagram")]:
        assert [l.service for l in find_links(msg(url, entities=[MessageEntity(type="url", offset=0, length=len(url))]))] \
            == [service], url

    post = {
        "code": "ABC", "caption": {"text": "Текст поста"}, "user": {"username": "neo"},
        "carousel_media": [
            {"image_versions2": {"candidates": [{"url": "https://cdn/s.jpg", "width": 100, "height": 100},
                                                {"url": "https://cdn/b.jpg", "width": 1080, "height": 1350}]}},
            {"video_versions": [{"url": "https://cdn/v.mp4", "width": 720, "height": 1280}],
             "image_versions2": {"candidates": [{"url": "https://cdn/cover.jpg", "width": 720, "height": 1280}]}},
        ],
    }
    page = ('<script type="application/json" data-sjs>{"x": {"code": "ABC"}}</script>'
            f'<script type="application/json" data-content-len="1" data-sjs>{json.dumps({"a": [post]})}</script>')
    found = _threads_post(page, "ABC")
    assert found is not None and found["caption"]["text"] == "Текст поста"
    media = _threads_media(found)
    assert [(x["url"], x["is_image"]) for x in media] == [("https://cdn/b.jpg", True), ("https://cdn/v.mp4", False)]
    assert _threads_post(page, "OTHER") is None
    assert _threads_media({"code": "T", "caption": {"text": "только текст"}}) == []


def test_download_caption_quote_and_overflow(tmp_path):
    from bot.chat import _download_caption
    from bot.downloader import Download, Link
    link = Link("https://www.instagram.com/reel/X/", "Instagram")
    cap, extra = _download_caption(Download(link=link, title="t", uploader="neo", description="Привет <3"))
    assert cap.endswith("<blockquote expandable>Привет &lt;3</blockquote>") and "neo" in cap and extra == ""
    long_text = "😀" * 600  # 1200 UTF-16 units: too long for a caption
    cap, extra = _download_caption(Download(link=link, title="t", uploader="neo", description=long_text))
    assert "blockquote" not in cap and extra == long_text
    cap, extra = _download_caption(Download(link=link, title="t", uploader=""))
    assert "blockquote" not in cap and extra == ""


def test_merge_cookies_keeps_other_sites():
    from bot.downloader import merge_cookies
    row = lambda dom, name, val: "\t".join([dom, "TRUE", "/", "TRUE", "0", name, val])
    old = "# Netscape HTTP Cookie File\n" + "\n".join([row(".youtube.com", "a", "1"), row(".threads.com", "s", "old")])
    new = "# Netscape HTTP Cookie File\n#HttpOnly_" + row(".threads.com", "s", "new") + "\n"
    merged = merge_cookies(old, new)
    assert row(".youtube.com", "a", "1") in merged
    assert "old" not in merged and "#HttpOnly_" + row(".threads.com", "s", "new") in merged
    assert merged.startswith("# Netscape HTTP Cookie File")


def test_draw_requests():
    from bot.draw import aspect_ratio, requested_image
    from aiogram.types import PhotoSize

    def ask(text, **kw):
        return requested_image(msg(f"@it_test_bot {text}", entities=[MessageEntity(type="mention", offset=0, length=12)],
                                   **kw), ME, private=False)

    for text in ["нарисуй кота", "Нарисуй, пожалуйста, закат", "можешь нарисовать дракона?", "сгенерируй картинку с котом",
                 "сделай мем про понедельник", "создай аватарку в стиле пиксель-арт", "draw a cat"]:
        assert ask(text) is not None, text
    for text in ["как нарисовать кота?", "сделай саммари", "что ты умеешь?", "сделай вывод", "кто нарисовал Мону Лизу?"]:
        assert ask(text) is None, text
    assert requested_image(msg("нарисуй кота"), ME, private=False) is None  # not addressed in a group
    assert requested_image(msg("нарисуй кота"), ME, private=True) is not None

    photo = Message(message_id=5, date=NOW, chat=GROUP, from_user=ALICE,
                    photo=[PhotoSize(file_id="p", file_unique_id="u", width=10, height=10)])
    edit = ask("переделай в стиле аниме", reply=photo)
    assert edit is not None and edit.source is photo
    assert ask("что на фото?", reply=photo) is None
    assert ask("нарисуй кота").source is None

    cmd = requested_image(msg("/draw@it_test_bot космос"), ME, private=False)
    assert cmd is not None and cmd.prompt == "космос"
    assert requested_image(msg("/draw@other_bot космос"), ME, private=False) is None

    assert aspect_ratio("обои на телефон") == "9:16"
    assert aspect_ratio("16:9 горы") == "16:9"
    assert aspect_ratio("кот") is None


def test_video_requests():
    from bot.draw import requested_image, video_seconds
    from aiogram.types import PhotoSize

    def ask(text, **kw):
        return requested_image(msg(f"@it_test_bot {text}", entities=[MessageEntity(type="mention", offset=0, length=12)],
                                   **kw), ME, private=False)

    photo = Message(message_id=5, date=NOW, chat=GROUP, from_user=ALICE,
                    photo=[PhotoSize(file_id="p", file_unique_id="u", width=10, height=10)])
    for text in ["оживи", "оживи фото, пусть улыбнётся", "сделай из этого видео", "анимируй", "пусть кот помашет лапой"]:
        r = ask(text, reply=photo)
        assert r is not None and r.video and r.source is photo, text
    for text in ["сними видео, как кот играет на гитаре", "сделай короткий ролик про море", "сгенерируй видео 10 сек"]:
        r = ask(text)
        assert r is not None and r.video and r.source is None, text
    r = ask("оживи")  # no photo: the bot explains how
    assert r is not None and r.video and r.prompt == ""
    for text in ["сделай саммари видео", "найди видео про котов", "оживи чат, а то все спят и молчат уже третий день"]:
        r = ask(text)
        assert r is None or not r.video, text
    assert ask("переделай в стиле аниме", reply=photo).video is False
    cmd = requested_image(msg("/video", reply=photo), ME, private=False)
    assert cmd is not None and cmd.video and cmd.source is photo and cmd.prompt
    assert video_seconds("кот, 8 секунд") == 8 and video_seconds("кот") == 6
    assert video_seconds("15 сек") == 10 and video_seconds("15 сек", owner=True) == 15


def test_voice_requests_and_plain_text():
    from bot.textutil import md_to_plain
    from bot.voice import requested_reading, wants_voice

    for q in ["ответь голосом, кто такой Гагарин", "расскажи анекдот голосом", "голосом: что такое квазар",
              "скажи вслух сколько будет 2+2", "tell me a joke in voice"]:
        assert wants_voice(q), q
    for q in ["как записать голосовое?", "почему голосовые не расшифровываются в чате", "что такое аудиокнига"]:
        assert not wants_voice(q), q

    src = Message(message_id=4, date=NOW, chat=GROUP, from_user=ALICE, text="Завтра в 10 у офиса")
    ment = [MessageEntity(type="mention", offset=0, length=12)]
    assert requested_reading(msg("@it_test_bot озвучь", entities=ment, reply=src), ME, private=False) == src.text
    assert requested_reading(msg("@it_test_bot прочитай вслух, пожалуйста", entities=ment, reply=src), ME,
                             private=False) == src.text
    assert requested_reading(msg("@it_test_bot озвучь", entities=ment), ME, private=False) is None  # nothing to read
    assert requested_reading(msg("@it_test_bot озвучь свой план на завтра", entities=ment, reply=src), ME,
                             private=False) is None

    plain = md_to_plain("**Привет** 👋\n- пункт [сайт](https://x.ai) и `код`\nhttps://example.com")
    assert plain == "Привет\nпункт сайт и код"


def test_stats_requests_and_build(tmp_path):
    import time as _time
    from types import SimpleNamespace
    from bot import summary

    ment = [MessageEntity(type="mention", offset=0, length=12)]
    assert summary.requested_stats(msg("/stats"), ME) == 7
    assert summary.requested_stats(msg("/stats 1"), ME) == 1
    assert summary.requested_stats(msg("@it_test_bot кто больше всех пишет?", entities=ment), ME) == 7
    assert summary.requested_stats(msg("@it_test_bot статистика за 3 дня", entities=ment), ME) == 3
    assert summary.requested_stats(msg("@it_test_bot как дела?", entities=ment), ME) is None
    assert summary.requested_hours(msg("@it_test_bot итоги недели", entities=ment), ME) == 168
    assert summary.requested_hours(msg("/summary неделя"), ME) == 168
    assert summary._period(168) == ("последнюю неделю", "недели")
    assert [summary._days(n) for n in (1, 2, 5, 11, 21)] == ["1 день", "2 дня", "5 дней", "11 дней", "21 день"]

    db = Database(tmp_path / "db.sqlite3")
    now = int(_time.time())
    rows = [(1, "Alice", "text")] * 5 + [(2, "Bob", "voice")] * 2 + [(3, "Eve", "photo")]
    for i, (uid, name, kind) in enumerate(rows):
        db.add_message(GROUP.id, i + 1, uid, name, kind, "hi", now - 3600)
    db.add_message(GROUP.id, 50, ME.id, "Бот", "bot", "ответ", now - 3000)
    db.add_message(GROUP.id, 51, ME.id, "Бот", "video", "(скачано из Instagram)", now - 3000)
    db.add_usage(GROUP.id, llm_requests=3, images=1)
    app = SimpleNamespace(db=db, me=ME, cfg=SimpleNamespace(timezone="UTC"))
    text = summary.build_stats(app, GROUP.id, 7)
    assert "Сообщений: **8** от **3**" in text
    assert text.index("🥇 Alice — 5") < text.index("🥈 Bob — 2")
    assert "🎙 голосовых: 2" in text and "📷 фото: 1" in text and "Скачала по ссылкам: 1" in text
    assert "ответила на 3 вопр." in text and "нарисовала 1" in text
    assert summary.build_stats(app, -1, 7) is None


def test_elevenlabs_client_picks_voice_and_parses_errors():
    import asyncio
    import httpx
    from bot.apis import APIError, ElevenLabsTTS

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("xi-api-key")))
        if request.url.path == "/v2/voices":
            return httpx.Response(200, json={"voices": [
                {"voice_id": "m1", "name": "Bob", "category": "premade", "labels": {"gender": "male"}},
                {"voice_id": "f1", "name": "Ann", "category": "premade", "labels": {"gender": "female"}},
                {"voice_id": "f2", "name": "Mine", "category": "cloned", "labels": {"gender": "female"}},
            ]})
        if request.url.path == "/v1/text-to-speech/f2":
            assert request.url.params["output_format"] == "mp3_44100_128"
            return httpx.Response(200, content=b"ID3mp3")
        return httpx.Response(401, json={"detail": {"status": "quota_exceeded", "message": "no credits left"}})

    async def go():
        c = ElevenLabsTTS("KEY", model="eleven_multilingual_v2")
        c._http = httpx.AsyncClient(base_url="https://api.elevenlabs.io", headers={"xi-api-key": "KEY"},
                                    transport=httpx.MockTransport(handler))
        assert await c.speech("привет") == b"ID3mp3"
        assert (c.voice_id, c.voice_name) == ("f2", "Mine")  # own female voice before premade ones
        assert all(k == "KEY" for _, _, k in seen)
        c.voice_id = "bad"
        try:
            await c.speech("привет")
        except APIError as exc:
            assert exc.account_problem and "quota_exceeded no credits left" in str(exc)
        else:
            raise AssertionError("expected APIError")
        await c.close()

    asyncio.run(go())


def test_search_only_when_asked_for_picture_questions():
    from bot.chat import search_wanted

    assert search_wanted("кто такой Гагарин", False)  # text questions: Grok decides itself
    assert not search_wanted("разгадай ребус", True)
    assert not search_wanted("что тут написано?", True)
    assert search_wanted("найди, что это за модель телефона", True)
    assert search_wanted("погугли эту ошибку", True)
    assert search_wanted("сколько это стоит сейчас?", True)



def test_signed_out_cookies_are_spotted():
    from bot.downloader import signed_out_sites

    def line(domain, name):
        return f"{domain}\tTRUE\t/\tTRUE\t0\t{name}\tv"

    visitor = "\n".join([line(".youtube.com", "PREF"), line(".youtube.com", "VISITOR_INFO1_LIVE"),
                          line(".tiktok.com", "sessionid"), line(".www.instagram.com", "csrftoken")])
    assert signed_out_sites(visitor) == ["instagram.com", "youtube.com"]
    signed_in = visitor + "\n" + line(".youtube.com", "__Secure-3PSID") + "\n#HttpOnly_" + line(".instagram.com", "sessionid")
    assert signed_out_sites(signed_in) == []
    assert signed_out_sites("") == []



def test_xai_transcribe_sends_multipart_with_file_last():
    import asyncio
    import httpx
    from bot.apis import XAIClient

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen.update(path=request.url.path, body=body, ctype=request.headers["content-type"])
        return httpx.Response(200, json={"text": " Встречаемся в 10 ", "language": "ru", "duration": 3.2})

    async def go():
        c = XAIClient("KEY", "https://api.x.ai/v1")
        c._http = httpx.AsyncClient(base_url="https://api.x.ai/v1", transport=httpx.MockTransport(handler))
        t = await c.transcribe(b"OggS-audio", "voice.ogg", "audio/ogg", "ru")
        assert (t.text, t.language) == ("Встречаемся в 10", "ru")
        assert seen["path"] == "/v1/stt" and seen["ctype"].startswith("multipart/form-data")
        body = seen["body"]
        assert body.index(b'name="language"') < body.index(b'name="format"') < body.index(b'name="file"')
        await c.transcribe(b"OggS-audio", "voice.ogg", "audio/ogg")
        assert b'name="language"' not in seen["body"] and b'name="format"' not in seen["body"]

    asyncio.run(go())


def test_names_are_picked_only_from_introductions():
    from bot.people import own_name, their_name

    assert own_name("меня зовут Дина", to_bot=False) == "Дина"
    assert own_name("зови меня просто саня, пожалуйста", to_bot=True) == "Саня"
    assert own_name("забудь моё имя", to_bot=True) == ""
    for text in ("как меня зовут?", "меня зовут гулять", "меня зовут не Саша", "зови меня Саня"):
        assert own_name(text, to_bot=False) is None, text
    assert own_name("зови меня когда закончишь", to_bot=True) is None
    assert their_name("это Дина") == "Дина" and their_name("её зовут Дина") == "Дина"
    assert their_name("это смешно") is None and their_name("это кто?") is None and their_name("это Дина?") is None
    assert their_name("Это Дина, запомни и называй её только так, курица ты") == "Дина"
    assert their_name("это Дина, правда красивая") is None


def test_a_member_is_named_by_how_they_are_signed():
    from bot.people import Member, named_member

    people = [Member(-1, -1, "Дурдом имени Ди", None, None, 1), Member(-1, 2, "Мандарин", "spb3", None, 1),
              Member(-1, 3, "Alex", None, None, 1), Member(-1, 4, "Alex", None, None, 1)]

    def named(text):
        found = named_member(text, people)
        return found and (found[0].user_id, found[1])

    assert named("Дурдом имени Ди это Дина, тебе понятно? Ну-ка покажи пример") == (-1, "Дина")
    assert named("запомни, «Дурдом имени Ди» — это Дина") == (-1, "Дина")
    assert named("Мандарин зовут Саша") == (2, "Саша") and named("@spb3 это Саша") == (2, "Саша")
    for text in ("Мандарин это Саша?", "Мандарин это смешно", "Мандарин это Катастрофа, я не могу", "Кто-то это Саша",
                 "Alex это Саша", "как зовут Мандарин?", "Мандарин это кто"):
        assert named(text) is None, text


def test_same_names_are_told_apart():
    from bot.people import Member, Roster

    def m(uid, name, username=None, nick=None):
        return Member(-1, uid, name, username, nick, uid)

    r = Roster([m(1, "Саша", "sasha_a"), m(2, "x", None, "саша"), m(3, "Дина")])
    assert (r.name(1, ""), r.name(2, ""), r.name(3, "")) == ("Саша (@sasha_a)", "саша #002", "Дина")
    assert r.name(99, "Новый\nчеловек") == "Новый человек"


def test_old_database_learns_its_members(tmp_path):
    import sqlite3
    import time
    from bot.db import Database

    path, now = tmp_path / "old.sqlite3", int(time.time())
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE messages (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, user_id INTEGER, author TEXT "
              "NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, date INTEGER NOT NULL, PRIMARY KEY (chat_id, message_id))")
    c.executemany("INSERT INTO messages VALUES(-5, ?, ?, ?, ?, 'x', ?)", [
        (1, 7, "Nikita B", "text", now - 50), (2, 7, "Форлорн", "text", now - 10), (3, 1087968824, "Чат", "text", now),
        (4, 777000, "Канал", "text", now), (5, 42, "Бот", "bot", now)])
    c.commit()
    c.close()
    for _ in range(2):  # the second start changes nothing
        db = Database(path)
        assert {m.user_id: m.name for m in db.members(-5)} == {7: "Форлорн", -5: "Чат"}
        assert db.get_message(-5, 3).user_id == -5
        db.set_nick(-5, 7, "Никита")
        db.close()
    assert Database(path).member(-5, 7).nick == "Никита"


def test_made_up_study_links_are_dropped():
    from bot.apis import ChatResult, Source
    from bot.chat import _sources_md, verified_links

    r = ChatResult("", 0, 0, sources=(Source("https://blog.example.com/a"),
                                      Source("https://pubmed.ncbi.nlm.nih.gov/12345/?utm=x"),
                                      Source("https://www.nature.com/articles/10.1038/s41586-020-1")))
    text = ("Есть [мета-анализ, 2020](https://pubmed.ncbi.nlm.nih.gov/12345) и [РКИ](https://doi.org/10.1038/s41586-020-1), "
            "а ещё [Smith, 2019](https://doi.org/10.1000/fake) и [доки](https://docs.python.org/3/).")
    out = verified_links(text, r)
    assert "[мета-анализ, 2020](https://pubmed" in out and "[РКИ](https://doi.org" in out and "docs.python.org" in out
    assert "10.1000/fake" not in out and "Smith, 2019" in out
    assert _sources_md(r, text=out) == ""  # already linked in the text
    assert _sources_md(r, text="без ссылок").index("pubmed") < _sources_md(r, text="без ссылок").index("blog")


def test_being_called_by_name(monkeypatch):
    from types import SimpleNamespace
    from bot import chat

    monkeypatch.setattr(chat, "BOT_NAMES", ["Амелия"])
    me = SimpleNamespace(first_name="Amelia")
    assert chat._called_by_name("Амелия, как дела?", me) == "как дела?"
    assert chat._called_by_name("эй амелия нарисуй кота", me) == "нарисуй кота"
    assert chat._called_by_name("ты где, Amelia?", me) == "ты где, Amelia?"
    assert chat._called_by_name("спроси у Амелии", me) is None and chat.mentions_me("спроси у Амелии", me)
    assert not chat.mentions_me("обычный разговор", me)
