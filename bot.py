import os, asyncio, logging
from tempfile import TemporaryDirectory
from collections import OrderedDict
import shutil
import youtube
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from dotenv import load_dotenv
import sqlite3
load_dotenv()
db=sqlite3.connect(os.getenv('BOT_DB_PATH', 'bot.db'))
db.execute('CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, lang TEXT)')
db.execute('CREATE TABLE IF NOT EXISTS yt_favorites (uid INTEGER, track TEXT, title TEXT, PRIMARY KEY(uid,track))')
db.commit()
dp=Dispatcher()
logger = logging.getLogger(__name__)
SEARCH_SLOTS = asyncio.Semaphore(4)
DOWNLOAD_SLOTS = asyncio.Semaphore(2)
BUSY = set()
TRACKS = OrderedDict()
ALLOWED_USERS = None

EXTRA = {
    'ru': ['Скачиваю аудио…', 'Подожди, предыдущий запрос ещё выполняется.',
           'Не удалось скачать или отправить MP3. Оригинал можно открыть на YouTube.',
           'Открыть на YouTube'],
    'kk': ['Аудио жүктелуде…', 'Алдыңғы сұрау әлі орындалып жатыр.',
           'MP3 жіберілмеді. Түпнұсқасын YouTube-та ашуға болады.', 'YouTube-та ашу'],
    'en': ['Downloading audio…', 'Your previous request is still running.',
           'Could not send the MP3. You can open the original on YouTube.', 'Open on YouTube'],
}

def remember(uid, key, track):
    TRACKS[(uid, key)] = track
    TRACKS.move_to_end((uid, key))
    if len(TRACKS) > 2048:
        TRACKS.popitem(last=False)

def can_use(uid):
    return ALLOWED_USERS is None or uid in ALLOWED_USERS

def language(uid):
    row = db.execute('SELECT lang FROM users WHERE id=?', (uid,)).fetchone()
    return row[0] if row and row[0] in T else 'ru'

def previous_track(uid, key):
    if (uid, key) in TRACKS:
        return TRACKS[(uid, key)]
    row = db.execute('SELECT title FROM yt_favorites WHERE uid=? AND track=?', (uid, key)).fetchone()
    return (row[0], 'YouTube') if row else None

T={'ru':['Напиши название песни или исполнителя','Ничего не найдено','Избранное','Сохранено','Не удалось получить аудио','Выбери язык'],'kk':['Әннің немесе орындаушының атын жаз','Ештеңе табылмады','Таңдаулылар','Сақталды','Аудионы алу мүмкін болмады','Тілді таңда'],'en':['Send a song or artist name','No results','Favorites','Saved','Audio unavailable','Choose language']}
def lang(uid):
    return T[language(uid)]

def kb(rows): return InlineKeyboardMarkup(inline_keyboard=rows)
def btn(t,d): return InlineKeyboardButton(text=t,callback_data=d)
@dp.message(Command('id'))
async def show_id(m: Message):
    if m.from_user and m.chat.type == 'private':
        await m.answer(str(m.from_user.id))

@dp.message(CommandStart())
@dp.message(Command('language'))
async def start(m:Message):
 if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id): return
 await m.answer(lang(m.from_user.id)[5],reply_markup=kb([[btn('Русский','lang:ru'),btn('Қазақша','lang:kk'),btn('English','lang:en')]]))
@dp.callback_query(F.data.startswith('lang:'))
async def setlang(c:CallbackQuery):
 if not can_use(c.from_user.id) or not isinstance(c.message, Message) or c.message.chat.type != 'private': return await c.answer()
 code = c.data.split(':', 1)[1]
 if code not in T:
  return await c.answer()
 db.execute('INSERT OR REPLACE INTO users VALUES (?,?)', (c.from_user.id, code))
 db.commit()
 await c.answer()
 await c.message.answer(lang(c.from_user.id)[0] + '\n/favorites')
@dp.message(Command('favorites'))
async def favorites(m:Message):
 if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id): return
 rows=db.execute('SELECT track,title FROM yt_favorites WHERE uid=? LIMIT 30',(m.from_user.id,)).fetchall(); await m.answer(lang(m.from_user.id)[2],reply_markup=kb([[btn(t[:60],'play:'+i)] for i,t in rows]) if rows else None)
@dp.message(F.text)
async def search(m: Message):
    if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id):
        return
    uid = m.from_user.id
    query = m.text.strip()
    if not query or query.startswith('/'):
        return
    if uid in BUSY or SEARCH_SLOTS.locked():
        return await m.answer(EXTRA[language(uid)][1])
    BUSY.add(uid)
    try:
        async with SEARCH_SLOTS:
            results = await youtube.search(query[:160])
        if not results:
            return await m.answer(lang(uid)[1])
        buttons = []
        for key, (name, artist) in results.items():
            remember(uid, key, (name, artist))
            buttons.append([btn(f'{name} · {artist}'[:62], f'play:{key}')])
        await m.answer('🎵', reply_markup=kb(buttons))
    except Exception as exc:
        logger.warning('Search failed: %s', type(exc).__name__)
        await m.answer(lang(uid)[4])
    finally:
        BUSY.discard(uid)

@dp.callback_query(F.data.startswith('play:'))
async def play(c: CallbackQuery):
    uid = c.from_user.id
    if not can_use(uid) or not isinstance(c.message, Message) or c.message.chat.type != 'private':
        return await c.answer()
    key = c.data.split(':', 1)[1]
    track = previous_track(uid, key)
    if not youtube.VIDEO_ID.fullmatch(key) or not track:
        return await c.answer(lang(uid)[4], show_alert=True)
    strings = EXTRA[language(uid)]
    if uid in BUSY or DOWNLOAD_SLOTS.locked():
        return await c.answer(strings[1], show_alert=True)
    BUSY.add(uid)
    try:
        await c.answer(strings[0])
        async with DOWNLOAD_SLOTS:
            with TemporaryDirectory(prefix='musicbot-') as temp:
                path = await youtube.download(key, temp)
                name, artist = track
                await c.message.answer_audio(
                    FSInputFile(path, filename='track.mp3'),
                    title=name[:64], performer=artist[:64],
                    caption=youtube.video_url(key),
                    reply_markup=kb([[btn('⭐', f'save:{key}')]]),
                )
    except Exception as exc:
        logger.warning('Audio failed: %s', type(exc).__name__)
        link = InlineKeyboardButton(text=strings[3], url=youtube.video_url(key))
        await c.message.answer(strings[2], reply_markup=kb([[link]]))
    finally:
        BUSY.discard(uid)

@dp.callback_query(F.data.startswith('save:'))
async def save(c: CallbackQuery):
    uid = c.from_user.id
    if not can_use(uid) or not isinstance(c.message, Message) or c.message.chat.type != 'private':
        return await c.answer()
    key = c.data.split(':', 1)[1]
    track = previous_track(uid, key)
    if not track or not youtube.VIDEO_ID.fullmatch(key):
        return await c.answer(lang(uid)[4], show_alert=True)
    db.execute('INSERT OR REPLACE INTO yt_favorites VALUES (?,?,?)', (uid, key, track[0]))
    db.commit()
    await c.answer(lang(uid)[3])

async def main():
    global ALLOWED_USERS
    logging.basicConfig(level=logging.INFO)
    token = os.getenv('BOT_TOKEN', '').strip()
    if not token:
        raise SystemExit('Вставь BOT_TOKEN в .env или Secrets.')
    raw = os.getenv('ALLOWED_USER_IDS', '').strip()
    try:
        ALLOWED_USERS = {int(part.strip()) for part in raw.split(',')} if raw else None
    except ValueError:
        raise SystemExit('ALLOWED_USER_IDS: перечисли числовые ID через запятую.')
    missing = [tool for tool in ('ffmpeg', 'ffprobe') if not shutil.which(tool)]
    if not (shutil.which('deno') or shutil.which('node')):
        missing.append('Deno или Node.js')
    if missing:
        raise SystemExit('Установи и добавь в PATH: ' + ', '.join(missing))
    from aiogram.client.session.aiohttp import AiohttpSession
    async with Bot(token, session=AiohttpSession(timeout=90)) as api:
        await dp.start_polling(api, close_bot_session=False)

if __name__ == '__main__':
    asyncio.run(main())
