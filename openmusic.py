"""Search Wikimedia Commons for openly licensed audio and convert to MP3."""
import asyncio
import html
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import aiohttp

API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "TRE-MUSICAL/1.1 (https://github.com/urazbekovasandikyz-debug/Musicalbot)"
LIMIT = 24_000_000
TYPES = {"audio/ogg", "audio/wav", "audio/x-wav", "audio/mpeg", "audio/flac",
         "audio/x-flac", "audio/mp4", "audio/midi", "application/ogg"} - {"audio/midi"}
LICENCES = {
    "CC0": "https://creativecommons.org/publicdomain/zero/1.0/",
    "Public domain": "https://creativecommons.org/publicdomain/mark/1.0/",
}
for _family in ("BY", "BY-SA"):
    for _version in ("2.0", "2.5", "3.0", "4.0"):
        LICENCES[f"CC {_family} {_version}"] = f"https://creativecommons.org/licenses/{_family.lower()}/{_version}/"

@dataclass(frozen=True)
class Track:
    name: str
    author: str
    licence: str
    licence_url: str
    source: str
    url: str
    duration: float

def cleaned(s):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", str(s))).split())

def canonical(s):
    return " ".join(re.findall(r"[^\W_]+", s.casefold()))

def audio_url(raw):
    u = urlsplit(raw)
    if (u.scheme != "https" or u.netloc != "upload.wikimedia.org"
            or not u.path.startswith("/wikipedia/commons/")):
        raise ValueError("Unexpected audio host or path")
    return urlunsplit((u.scheme, u.netloc, u.path, "", ""))

def decode(page):
    info = (page.get("imageinfo") or [{}])[0]
    meta = info.get("extmetadata") or {}
    def value(key):
        return cleaned(meta.get(key, {}).get("value", ""))
    lic = value("LicenseShortName")
    size, duration = info.get("size", 0), info.get("duration", 0)
    if (info.get("mime") not in TYPES or lic not in LICENCES
            or not isinstance(size, (int, float)) or not 0 < size <= LIMIT
            or not isinstance(duration, (int, float)) or not 10 <= duration <= 1800):
        return None
    author = value("Artist")
    if not author and lic.startswith("CC BY"):
        return None
    name = re.sub(r"\.[A-Za-z0-9]{2,6}$", "", page.get("title", "").removeprefix("File:")).strip()
    pid = page.get("pageid")
    if not name or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        url = audio_url(info.get("url", ""))
    except ValueError:
        return None
    licence_url = LICENCES[lic]
    if lic.startswith("CC BY"):
        raw_license = urlsplit(value("LicenseUrl"))
        default_path = urlsplit(licence_url).path
        if raw_license.hostname != "creativecommons.org" or not raw_license.path.startswith(default_path):
            return None
        licence_url = "https://creativecommons.org" + raw_license.path
    return Track(name[:100], author[:160], lic, licence_url,
                 f"https://commons.wikimedia.org/wiki/Special:Redirect/page/{pid}", url, duration)

def session(seconds):
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=seconds),
                                 headers={"User-Agent": USER_AGENT}, trust_env=True)

async def search(query, *, max_results=5):
    query = canonical(query)[:160]
    if not query:
        return {}
    params = {
        "action": "query", "generator": "search", "gsrnamespace": "6",
        "gsrsearch": f"{query} filetype:audio", "gsrlimit": "30",
        "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata",
        "iiextmetadatafilter": "LicenseShortName|LicenseUrl|Artist",
        "format": "json", "formatversion": "2",
    }
    async with session(8) as client:
        async with client.get(API, params=params, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError("Open catalog HTTP error")
            payload = await response.json()
    if payload.get("error"):
        raise RuntimeError("Open catalog API error")
    result = {}
    for page in sorted(payload.get("query", {}).get("pages", []), key=lambda p: p.get("index", 999)):
        track = decode(page)
        if track:
            result[str(page["pageid"])] = track
        if len(result) >= max_results:
            break
    return result

async def download(track, directory):
    src, dst = Path(directory) / "source.audio", Path(directory) / "track.mp3"
    size = 0
    async with session(30) as client:
        async with client.get(audio_url(track.url), allow_redirects=False) as response:
            if response.status != 200 or (response.content_length or 0) > LIMIT:
                raise RuntimeError("Audio unavailable or too large")
            with src.open("wb") as out:
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > LIMIT:
                        raise RuntimeError("Audio exceeds limit")
                    out.write(chunk)
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", "ogg,wav,mp3,flac,mov", "-i", str(src), "-map", "0:a:0",
        "-map_metadata", "-1", "-t", "1800", "-c:a", "libmp3lame", "-b:a", "128k",
        str(dst), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        code = await asyncio.wait_for(process.wait(), 40)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
        raise
    if code or not dst.is_file() or not 0 < dst.stat().st_size <= 30_000_000:
        raise RuntimeError("MP3 conversion failed")
    return dst
