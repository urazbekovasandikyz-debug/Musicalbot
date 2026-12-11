"""Search and extract audio via the maintained yt-dlp CLI."""
import asyncio
import json
import logging
import os
import re
import signal
import shutil
import sys
from pathlib import Path

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}", re.ASCII)
MAX_AUDIO = 49_000_000
MAX_DURATION = 30 * 60
LOGGER = logging.getLogger(__name__)

class MediaError(Exception):
    pass

def diagnose_ytdlp(stderr, stdout=b""):
    """Return an allowlisted category; never log output containing URLs or user data."""
    error = (stderr + b"\n" + stdout).decode("utf-8", errors="replace").casefold()
    if any(word in error for word in ("confirm you're not a bot", "confirm you’re not a bot",
                                      "sign in to confirm your age", "login_required",
                                      "sign in to confirm", "login required", "http error 401")):
        return "youtube sign-in required"
    if any(word in error for word in ("http error 403", "http error 429",
                                      "too many requests", "rate-limit")):
        return "upstream access limited"
    if any(word in error for word in ("ffmpeg not found", "ffprobe and ffmpeg not found",
                                      "postprocessing:", "conversion failed")):
        return "conversion error"
    if any(word in error for word in ("filesize is larger", "larger than max",
                                      "does not pass filter")):
        return "duration or size limit"
    if any(word in error for word in ("no video formats", "requested format is not available",
                                      "no supported javascript runtime", "jsc challenge")):
        return "audio format unavailable"
    if any(word in error for word in ("private video", "video unavailable",
                                      "not available in your country", "members-only")):
        return "video unavailable"
    if any(word in error for word in ("certificate_verify_failed", "certificate verify failed",
                                      "timed out", "temporary failure in name resolution")):
        return "upstream connection failed"
    return "unclassified downloader error"


def video_url(video_id):
    if not VIDEO_ID.fullmatch(video_id):
        raise MediaError("Invalid video ID")
    return f"https://www.youtube.com/watch?v={video_id}"

async def run_ytdlp(*args, timeout):
    # Don't inherit application secrets or user yt-dlp settings.
    env = {key: value for key, value in os.environ.items()
           if key in {"PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP",
                      "TMP", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
                      "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                      "http_proxy", "https_proxy", "all_proxy", "no_proxy",
                      "NODE_EXTRA_CA_CERTS", "NODE_USE_ENV_PROXY"}}
    runtime = ("--js-runtimes", "node") if not shutil.which("deno") and shutil.which("node") else ()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-progress",
        "--compat-options", "no-certifi", "--extractor-retries", "1",
        "--socket-timeout", "12", "--retries", "1", *runtime, *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env, start_new_session=(os.name == "posix"),
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()
        raise
    if process.returncode:
        reason = diagnose_ytdlp(stderr, stdout)
        LOGGER.warning("Audio downloader status: %s", reason)
        raise MediaError(reason)
    return stdout

async def search(query):
    raw = await run_ytdlp("--flat-playlist", "--dump-single-json", "--",
                          f"ytsearch10:{query}", timeout=30)
    entries = json.loads(raw).get("entries") or []
    result = {}
    for row in entries:
        if not isinstance(row, dict):
            continue
        key, name, duration = row.get("id"), row.get("title"), row.get("duration")
        if not isinstance(key, str) or not VIDEO_ID.fullmatch(key) or not name:
            continue
        if row.get("live_status") in {"is_live", "is_upcoming"}:
            continue
        if isinstance(duration, (int, float)) and duration > MAX_DURATION:
            continue
        result.setdefault(key, (name, row.get("channel") or row.get("uploader") or "YouTube",
                                duration if isinstance(duration, (int, float)) and duration > 0 else None))
    return result

async def download(video_id, directory):
    await run_ytdlp(
        "--no-playlist",
        "--match-filters", "duration <= 1800 & !is_live",
        "--max-filesize", "48M", "-f", "bestaudio/best",
        "-x", "--audio-format", "mp3", "--audio-quality", "128K",
        "-o", str(Path(directory) / "audio.%(ext)s"), "--",
        video_url(video_id), timeout=150,
    )
    target = Path(directory) / "audio.mp3"
    if not target.is_file() or not 0 < target.stat().st_size <= MAX_AUDIO:
        LOGGER.warning("Audio downloader status: no playable MP3 after conversion")
        raise MediaError("No playable file within the Telegram size limit")
    return target
