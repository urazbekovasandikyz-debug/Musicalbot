import json
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.methods import SendAudio, SendMessage
from aiogram.types import FSInputFile, Update

with TemporaryDirectory() as temp, chdir(temp):
    import bot
    import youtube
    bot.db.close()
    bot.db = bot.sqlite3.connect(":memory:")
    bot.db.executescript("""
    CREATE TABLE users (id INTEGER PRIMARY KEY, lang TEXT);
    CREATE TABLE yt_favorites(uid INTEGER, track TEXT, title TEXT, PRIMARY KEY(uid,track));
    """)

KEY = "aBc_123-XYZ"
USER = {"id": 7, "is_bot": False, "first_name": "Test"}
MESSAGE = {"message_id": 1, "date": 1700000000,
           "chat": {"id": 7, "type": "private"}, "from": USER}

class Flow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = Bot("123456:offline-test")
        self.addAsyncCleanup(self.api.session.close)
        self.sent = []
        async def capture(api, method, **kw):
            if isinstance(method, SendAudio):
                self.assertIsInstance(method.audio, FSInputFile)
                self.assertTrue(Path(method.audio.path).is_file())
            self.sent.append(method)
            return True
        self.api.session.make_request = capture
        bot.TRACKS.clear()
        bot.db.executescript("DELETE FROM users; DELETE FROM yt_favorites;")
        bot.ALLOWED_USERS = None

    async def send(self, text):
        data = dict(MESSAGE, text=text)
        if text.startswith('/'):
            data["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        await bot.dp.feed_update(self.api, Update.model_validate({"update_id": 1, "message": data}))

    async def press(self, data):
        callback = {"id": "1", "from": USER, "chat_instance": "private",
                    "data": data, "message": dict(MESSAGE, text="🎵")}
        await bot.dp.feed_update(self.api, Update.model_validate({"update_id": 2, "callback_query": callback}))

    async def test_search_play_save(self):
        async def fixture_download(key, temp):
            self.assertEqual(key, KEY)
            path = Path(temp, "audio.mp3")
            path.write_bytes(b"test fixture")
            return path
        with patch.object(youtube, "search", new=AsyncMock(return_value={KEY: ("Song", "Artist")})):
            await self.send("Song")
        self.assertEqual(self.sent[-1].reply_markup.inline_keyboard[0][0].callback_data, f"play:{KEY}")
        with patch.object(youtube, "download", new=fixture_download):
            await self.press(f"play:{KEY}")
        self.assertIsInstance(self.sent[-1], SendAudio)
        self.assertFalse(Path(self.sent[-1].audio.path).exists())
        await self.press(f"save:{KEY}")
        await self.send("/favorites")
        self.assertEqual(self.sent[-1].reply_markup.inline_keyboard[0][0].text, "Song")

    async def test_fallback_and_forged_id(self):
        downloader = AsyncMock(side_effect=youtube.MediaError())
        with patch.object(youtube, "download", new=downloader):
            await self.press(f"play:{KEY}")
            downloader.assert_not_called()
            bot.remember(USER["id"], KEY, ("Song", "A"))
            await self.press(f"play:{KEY}")
        self.assertIsInstance(self.sent[-1], SendMessage)
        self.assertEqual(self.sent[-1].reply_markup.inline_keyboard[0][0].url, youtube.video_url(KEY))

    async def test_search_filters_entries(self):
        sample = {"entries": [dict(id=KEY, title="Track"), dict(id="invalid", title="Bad"),
                              dict(id="bBc_123-XYZ", title="Live", live_status="is_live"),
                              dict(id="cBc_123-XYZ", title="Long", duration=1900)]}
        with patch.object(youtube, "run_ytdlp", new=AsyncMock(return_value=json.dumps(sample).encode())) as run:
            result = await youtube.search("track")
        self.assertEqual(result, {KEY: ("Track", "YouTube")})
        self.assertEqual(run.await_args.args[-1], "ytsearch10:track")

    async def test_token_is_required(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(SystemExit, "BOT_TOKEN"):
                await bot.main()
