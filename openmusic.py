"""Search Wikimedia Commons for openly licensed audio and convert to MP3."""
import asyncio
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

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

ARCHIVE_ORIGIN = "https://archive.org"
ARCHIVE_LIMIT = 44_000_000
ARCHIVE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ARCHIVE_HOST = re.compile(r"(?:ia|dn)[0-9]+(?:\.(?:us|ca|eu))?\.archive\.org")

def archive_license(raw):
    if not isinstance(raw, str):
        return None
    u = urlsplit(raw)
    if u.scheme not in {"http", "https"} or u.netloc != "creativecommons.org":
        return None
    path = u.path.rstrip("/") + "/"
    for key, url in LICENCES.items():
        if key == "Public domain":
            continue
        if path == urlsplit(url).path:
            return key, url
    return None

def archive_tracks(record, item):
    meta = record.get("metadata") or {}
    collections = meta.get("collection", [])
    if isinstance(collections, str):
        collections = [collections]
    license_info = archive_license(meta.get("licenseurl"))
    if ("netlabels" not in collections or meta.get("identifier") != item
            or meta.get("mediatype") != "audio" or not license_info
            or meta.get("access-restricted-item") in ("true", True)):
        return []
    license_name, license_url = license_info
    result = []
    for f in (record.get("files") or [])[:500]:
        filename = f.get("name", "")
        if (not isinstance(filename, str) or not filename.lower().endswith(".mp3")
                or "/" in filename or "\\" in filename or f.get("source") != "original"
                or f.get("private") in ("true", True)
                or f.get("format") not in {"MP3", "64Kbps MP3", "128Kbps MP3", "VBR MP3", "320Kbps MP3"}):
            continue
        name, artist = cleaned(f.get("title") or ""), cleaned(f.get("artist") or meta.get("creator") or "")
        try:
            seconds, size = float(f["length"]), int(f["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if not name or not artist or not 10 <= seconds <= 1800 or not 0 < size <= ARCHIVE_LIMIT:
            continue
        result.append(Track(name[:100], artist[:160], license_name, license_url,
                            f"{ARCHIVE_ORIGIN}/details/{item}",
                            f"{ARCHIVE_ORIGIN}/download/{item}/{quote(filename, safe='')}", seconds))
    return result

async def archive_json(response, size_limit):
    result = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        result.extend(chunk)
        if len(result) > size_limit:
            raise RuntimeError("Netlabels metadata exceeds limit")
    return json.loads(result)

async def archive_search(title, artist=""):
    title, artist = canonical(title)[:120], canonical(artist)[:120]
    clauses = []
    if artist:
        clauses.append(f'(creator:"{artist}" OR title:"{artist}")')
    if title:
        clauses.append(f'title:"{title}"')
    if not clauses:
        return []
    async with session(7) as client:
        async def lookup(clause):
            async with client.get(
                ARCHIVE_ORIGIN + "/advancedsearch.php",
                params={"q": f"collection:netlabels AND mediatype:audio AND {clause}",
                        "fl[]": "identifier", "rows": 5, "output": "json"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise RuntimeError("Netlabels search unavailable")
                found = await archive_json(response, 128_000)
                return [row.get("identifier", "") for row in found.get("response", {}).get("docs", [])]
        async def read(item):
            async with client.get(ARCHIVE_ORIGIN + "/metadata/" + item, allow_redirects=False) as response:
                if response.status != 200:
                    return []
                return archive_tracks(await archive_json(response, 2_000_000), item)
        lists = await asyncio.gather(*(lookup(clause) for clause in clauses), return_exceptions=True)
        if all(isinstance(rows, Exception) for rows in lists):
            raise RuntimeError("Netlabels search unavailable")
        ids = list(dict.fromkeys(item for rows in lists if isinstance(rows, list) for item in rows
                                 if isinstance(item, str) and ARCHIVE_ID.fullmatch(item)))[:7]
        chunks = await asyncio.gather(*(read(item) for item in ids
                                        if isinstance(item, str) and ARCHIVE_ID.fullmatch(item)),
                                      return_exceptions=True)
    return [entry for chunk in chunks if isinstance(chunk, list) for entry in chunk]

def archive_media(url, initial=False):
    u = urlsplit(url)
    if u.scheme != "https" or u.netloc != u.hostname:
        raise ValueError("Unexpected Netlabels media host")
    if u.hostname == "archive.org" and u.path.startswith("/download/"):
        return
    if not initial and ARCHIVE_HOST.fullmatch(u.hostname or "") and "/items/" in u.path:
        return
    raise ValueError("Unexpected Netlabels media URL")

async def download_archive(track, directory):
    url = track.url
    archive_media(url, initial=True)
    path = Path(directory) / "track.mp3"
    size = 0
    async with session(45) as client:
        for _ in range(4):
            archive_media(url)
            async with client.get(url, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308} and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status != 200 or (response.content_length or 0) > ARCHIVE_LIMIT:
                    raise RuntimeError("Netlabels file unavailable")
                with path.open("wb") as out:
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > ARCHIVE_LIMIT:
                            raise RuntimeError("Netlabels file exceeds limit")
                        out.write(chunk)
                break
        else:
            raise RuntimeError("Too many Netlabels redirects")
    if not size:
        raise RuntimeError("Empty Netlabels file")
    probe = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "mp3",
        "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
        str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        data, _ = await asyncio.wait_for(probe.communicate(), 8)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            probe.kill()
        except ProcessLookupError:
            pass
        await probe.wait()
        raise
    if probe.returncode or data.strip() != b"mp3":
        raise RuntimeError("Not an MP3")
    return path

async def download(track, directory):
    if track.url.startswith(ARCHIVE_ORIGIN + "/download/"):
        return await download_archive(track, directory)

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
