import os, asyncio, logging, re
from tempfile import TemporaryDirectory
from collections import OrderedDict
import shutil
import youtube
import openmusic
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile, BotCommand, BotCommandScopeChat
from dotenv import load_dotenv
import sqlite3
load_dotenv()
db=sqlite3.connect(os.getenv('BOT_DB_PATH', 'bot.db'))
db.execute('CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, lang TEXT)')
db.execute('CREATE TABLE IF NOT EXISTS yt_favorites (uid INTEGER, track TEXT, title TEXT, PRIMARY KEY(uid,track))')
if 'artist' not in {row[1] for row in db.execute('PRAGMA table_info(yt_favorites)')}:
    db.execute('ALTER TABLE yt_favorites ADD COLUMN artist TEXT')
    db.execute('ALTER TABLE yt_favorites ADD COLUMN duration REAL')
db.commit()
dp=Dispatcher()
logger = logging.getLogger(__name__)
SEARCH_SLOTS = asyncio.Semaphore(4)
DOWNLOAD_SLOTS = asyncio.Semaphore(2)
BUSY = set()
TRACKS = OrderedDict()
OPEN_TRACKS = OrderedDict()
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

OPEN_COPY = {
    'ru': ('🎵 MP3 из открытого каталога', '▶️ YouTube', 'В открытом каталоге нет MP3 по этому запросу.',
           'Открытый каталог временно недоступен.', 'Список устарел. Напиши запрос ещё раз.',
           'Не удалось отправить MP3. Попробуй позже.', 'Источник', 'Преобразовано в MP3.'),
    'kk': ('🎵 Ашық каталогтан MP3', '▶️ YouTube', 'Ашық каталогта бұл сұрауға сай MP3 жоқ.',
           'Ашық каталог уақытша қолжетімсіз.', 'Тізім ескірді. Сұрауды қайта жаз.',
           'MP3 жіберілмеді. Кейінірек қайталап көр.', 'Дереккөз', 'MP3 форматына түрлендірілді.'),
    'en': ('🎵 MP3 from the open catalog', '▶️ YouTube', 'No MP3 matches in the open catalog.',
           'The open catalog is temporarily unavailable.', 'Results expired. Search again.',
           'Could not send the MP3. Try again later.', 'Source', 'Converted to MP3.'),
}

SELECT_COPY = {
    'ru': ('Выбери трек. После выбора поищу MP3.', 'Ищу MP3 этого трека…',
           'Этот трек не нашёл в открытом каталоге MP3.', 'Напиши /mp3 и название трека.'),
    'kk': ('Тректі таңда. Содан кейін MP3 іздеймін.', 'Осы тректің MP3 файлын іздеп жатырмын…',
           'Бұл трек ашық MP3 каталогында табылмады.', '/mp3 және трек атауын жаз.'),
    'en': ('Choose a track. I’ll look for its MP3.', 'Looking for this track’s MP3…',
           'This track wasn’t found in the open MP3 catalog.', 'Type /mp3 and a track name.'),
}

def remember(uid, key, track):
    TRACKS[(uid, key)] = track
    TRACKS.move_to_end((uid, key))
    if len(TRACKS) > 2048:
        TRACKS.popitem(last=False)

def can_use(uid):
    return ALLOWED_USERS is None or uid in ALLOWED_USERS

# The personal Telegram menu keeps the selected language across free-host restarts.
COMMAND_COPY = {
    'ru': ('Искать музыку', 'Избранное', 'Сменить язык'),
    'kk': ('Музыка іздеу', 'Таңдаулылар', 'Тілді өзгерту'),
    'en': ('Find music', 'Favorites', 'Change language'),
}
COMMAND_NAMES = ('start', 'favorites', 'language')

def cache_language(uid, code):
    db.execute('INSERT OR REPLACE INTO users VALUES (?,?)', (uid, code))
    db.commit()

async def saved_language(api, uid):
    row = db.execute('SELECT lang FROM users WHERE id=?', (uid,)).fetchone()
    if row and row[0] in COMMAND_COPY:
        return row[0]
    commands = await api.get_my_commands(scope=BotCommandScopeChat(chat_id=uid), request_timeout=5)
    menu = {cmd.command: cmd.description for cmd in commands}
    for code, copy in COMMAND_COPY.items():
        if all(menu.get(name) == label for name, label in zip(COMMAND_NAMES, copy)):
            cache_language(uid, code)
            return code
    return None

async def language(api, uid):
    try:
        return await saved_language(api, uid) or 'ru'
    except Exception as exc:
        logger.warning('Language lookup failed: %s', type(exc).__name__)
        return 'ru'

def previous_track(uid, key):
    if (uid, key) in TRACKS:
        return TRACKS[(uid, key)]
    row = db.execute('SELECT title,artist,duration FROM yt_favorites WHERE uid=? AND track=?',
                     (uid, key)).fetchone()
    return (row[0], row[1] or 'YouTube', row[2]) if row else None

T={'ru':['Напиши название песни или исполнителя','Ничего не найдено','Избранное','Сохранено','Не удалось получить аудио','Выбери язык'],'kk':['Әннің немесе орындаушының атын жаз','Ештеңе табылмады','Таңдаулылар','Сақталды','Аудионы алу мүмкін болмады','Тілді таңда'],'en':['Send a song or artist name','No results','Favorites','Saved','Audio unavailable','Choose language']}
def kb(rows): return InlineKeyboardMarkup(inline_keyboard=rows)
def btn(t,d): return InlineKeyboardButton(text=t,callback_data=d)
@dp.message(Command('id'))
async def show_id(m: Message):
    if m.from_user and m.chat.type == 'private':
        await m.answer(str(m.from_user.id))

def language_keyboard():
    return kb([[btn('Русский','lang:ru'), btn('Қазақша','lang:kk'), btn('English','lang:en')]])

async def greet(m, code):
    await m.answer(T[code][0] + '\n/favorites · /language')

@dp.message(CommandStart())
async def start(m: Message, bot: Bot):
    if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id):
        return
    try:
        code = await saved_language(bot, m.from_user.id)
    except Exception as exc:
        logger.warning('Language lookup failed: %s', type(exc).__name__)
        return await m.answer('Не удалось проверить язык. Попробуй /start ещё раз.')
    if code:
        return await greet(m, code)
    await m.answer('Выбери язык / Тілді таңда / Choose language', reply_markup=language_keyboard())

@dp.message(Command('language'))
async def change_language(m: Message, bot: Bot):
    if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id):
        return
    code = await language(bot, m.from_user.id)
    await m.answer(T[code][5], reply_markup=language_keyboard())

@dp.callback_query(F.data.startswith('lang:'))
async def setlang(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if not can_use(uid) or not isinstance(c.message, Message) or c.message.chat.type != 'private':
        return await c.answer()
    code = c.data.split(':', 1)[1]
    if code not in COMMAND_COPY:
        return await c.answer()
    commands = [BotCommand(command=name, description=label)
                for name, label in zip(COMMAND_NAMES, COMMAND_COPY[code])]
    try:
        saved = await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=uid), request_timeout=5)
        if not saved:
            raise RuntimeError('Telegram did not save the menu')
    except Exception as exc:
        logger.warning('Language save failed: %s', type(exc).__name__)
        return await c.answer({'ru': 'Не удалось сохранить язык. Нажми ещё раз.',
                               'kk': 'Тіл сақталмады. Қайта бас.',
                               'en': 'Could not save the language. Tap again.'}[code], show_alert=True)
    cache_language(uid, code)
    await c.answer()
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception as exc:
        logger.info('Could not clear language buttons: %s', type(exc).__name__)
    await greet(c.message, code)

@dp.message(Command('favorites'))
async def favorites(m: Message, bot: Bot):
 if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id): return
 rows=db.execute('SELECT track,title FROM yt_favorites WHERE uid=? LIMIT 30',(m.from_user.id,)).fetchall(); await m.answer(T[await language(bot, m.from_user.id)][2],reply_markup=kb([[btn(t[:60],'play:'+i)] for i,t in rows]) if rows else None)
@dp.message(Command('mp3'))
async def open_search(m: Message, bot: Bot, command: CommandObject):
    if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id):
        return
    uid = m.from_user.id
    code = await language(bot, uid)
    query = (command.args or '').strip()
    if not query:
        return await m.answer(SELECT_COPY[code][3])
    if uid in BUSY or SEARCH_SLOTS.locked():
        return await m.answer(EXTRA[code][1])
    BUSY.add(uid)
    try:
        async with SEARCH_SLOTS:
            audio = await openmusic.search(query[:160])
        label = OPEN_COPY[code]
        if not audio:
            return await m.answer(label[2])
        buttons = []
        for key, track in audio.items():
            cache_key = (uid, key)
            OPEN_TRACKS[cache_key] = track
            OPEN_TRACKS.move_to_end(cache_key)
            if len(OPEN_TRACKS) > 2048:
                OPEN_TRACKS.popitem(last=False)
            buttons.append([btn(f'🎵 MP3 · {track.name} · {track.author}'[:64], f'open:{key}')])
        await m.answer(label[0], reply_markup=kb(buttons))
    except Exception as exc:
        logger.warning('Open catalog search failed: %s', type(exc).__name__)
        await m.answer(OPEN_COPY[code][3])
    finally:
        BUSY.discard(uid)

@dp.message(F.text)
async def search(m: Message, bot: Bot):
    if not m.from_user or m.chat.type != 'private' or not can_use(m.from_user.id):
        return
    uid = m.from_user.id
    query = m.text.strip()
    if not query or query.startswith('/'):
        return
    code = await language(bot, uid)
    if uid in BUSY or SEARCH_SLOTS.locked():
        return await m.answer(EXTRA[code][1])
    BUSY.add(uid)
    try:
        async with SEARCH_SLOTS:
            videos = await youtube.search(query[:160])
        if not videos:
            return await m.answer(T[code][1])
        buttons = []
        for key, track in videos.items():
            name, artist, _ = track
            remember(uid, key, track)
            buttons.append([btn(f'{name} · {artist}'[:64], f'play:{key}')])
        await m.answer(SELECT_COPY[code][0], reply_markup=kb(buttons))
    except Exception as exc:
        logger.warning('YouTube search failed: %s', type(exc).__name__)
        await m.answer(T[code][4])
    finally:
        BUSY.discard(uid)

def selection_keys(title, channel):
    # Remove only video presentation labels; keep remix, live and version qualifiers.
    title = re.sub(r'\s*[\[(](?:official (?:music )?video|official audio|lyric video|lyrics|visualizer)[\])]\s*$',
                   '', title, flags=re.I)
    channel = re.sub(r'\s*-\s*Topic\s*$', '', channel, flags=re.I)
    if re.search(r'VEVO$', channel) and len(channel) > 4:
        channel = channel[:-4].strip()
    artists = {openmusic.canonical(channel)} - {'', 'youtube'}
    if re.search(r'\s+[–—-]\s+', title):
        artist, title = re.split(r'\s+[–—-]\s+', title, maxsplit=1)
        artists = {openmusic.canonical(artist)} - {''}
    return title, openmusic.canonical(title), artists

async def find_selected_mp3(name, artist, duration):
    title, title_key, artists = selection_keys(name, artist)
    if not title_key or not artists:
        return None
    commons, archive = await asyncio.gather(
        openmusic.search(title[:160], max_results=20),
        openmusic.archive_search(title, sorted(artists)[0]),
        return_exceptions=True,
    )
    if isinstance(commons, Exception) and isinstance(archive, Exception):
        raise RuntimeError('No MP3 catalog is available')
    candidates = list(commons.values()) if isinstance(commons, dict) else []
    if isinstance(archive, list):
        candidates.extend(archive)
    for entry in candidates:
        if (openmusic.canonical(entry.name) != title_key
                or openmusic.canonical(entry.author) not in artists):
            continue
        if duration is None and entry.duration < 45:
            continue
        if duration is not None and abs(entry.duration - duration) > max(8, duration * .12):
            continue
        return entry
    return None

async def deliver_open_audio(c, track, code):
    with TemporaryDirectory(prefix='musicbot-open-') as temp:
        path = await openmusic.download(track, temp)
        labels = OPEN_COPY[code]
        credit = f'{track.name} · {track.author}' if track.author else track.name
        caption = f'{credit}\n{track.licence}: {track.licence_url}\n{labels[6]}: {track.source}'
        if not track.url.startswith(openmusic.ARCHIVE_ORIGIN + '/download/'):
            caption += '\n' + labels[7]
        await c.message.answer_audio(FSInputFile(path, filename='track.mp3'),
                                     title=track.name[:64], performer=track.author[:64] or None,
                                     caption=caption.strip())
    logger.info('Open MP3 delivered')

@dp.callback_query(F.data.startswith('open:'))
async def play_open(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if not can_use(uid) or not isinstance(c.message, Message) or c.message.chat.type != 'private':
        return await c.answer()
    code = await language(bot, uid)
    track = OPEN_TRACKS.get((uid, c.data.split(':', 1)[1]))
    if not track:
        return await c.answer(OPEN_COPY[code][4], show_alert=True)
    if uid in BUSY or DOWNLOAD_SLOTS.locked():
        return await c.answer(EXTRA[code][1], show_alert=True)
    BUSY.add(uid)
    try:
        await c.answer(EXTRA[code][0])
        async with DOWNLOAD_SLOTS:
            await deliver_open_audio(c, track, code)
    except Exception as exc:
        logger.warning('Open MP3 failed: %s', type(exc).__name__)
        await c.message.answer(OPEN_COPY[code][5])
    finally:
        BUSY.discard(uid)

@dp.callback_query(F.data.startswith('play:'))
async def play(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if not can_use(uid) or not isinstance(c.message, Message) or c.message.chat.type != 'private':
        return await c.answer()
    key = c.data.split(':', 1)[1]
    track = previous_track(uid, key)
    code = await language(bot, uid)
    if not youtube.VIDEO_ID.fullmatch(key) or not track:
        return await c.answer(OPEN_COPY[code][4], show_alert=True)
    if uid in BUSY or DOWNLOAD_SLOTS.locked():
        return await c.answer(EXTRA[code][1], show_alert=True)
    BUSY.add(uid)
    name, artist, duration = track
    try:
        await c.answer(SELECT_COPY[code][1])
        async with DOWNLOAD_SLOTS:
            try:
                match = await find_selected_mp3(name, artist, duration)
                message = SELECT_COPY[code][2]
            except Exception as exc:
                logger.warning('Selected MP3 lookup failed: %s', type(exc).__name__)
                match = None
                message = OPEN_COPY[code][3]
            if match:
                try:
                    await deliver_open_audio(c, match, code)
                    return
                except Exception as exc:
                    logger.warning('Open MP3 failed: %s', type(exc).__name__)
                    message = OPEN_COPY[code][5]
        link = InlineKeyboardButton(text=EXTRA[code][3], url=youtube.video_url(key))
        await c.message.answer(message, reply_markup=kb([[link, btn('⭐', f'save:{key}')]]))
    finally:
        BUSY.discard(uid)

@dp.callback_query(F.data.startswith('save:'))
async def save(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if not can_use(uid) or not isinstance(c.message, Message) or c.message.chat.type != 'private':
        return await c.answer()
    key = c.data.split(':', 1)[1]
    track = previous_track(uid, key)
    if not track or not youtube.VIDEO_ID.fullmatch(key):
        return await c.answer(T[await language(bot, uid)][4], show_alert=True)
    db.execute('INSERT OR REPLACE INTO yt_favorites (uid,track,title,artist,duration) VALUES (?,?,?,?,?)',
               (uid, key, *track))
    db.commit()
    await c.answer(T[await language(bot, uid)][3])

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
