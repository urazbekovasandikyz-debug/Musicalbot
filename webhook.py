"""Render web process; Telegram webhooks wake the free instance on demand."""
import asyncio
import hashlib
import hmac
import logging
import os
import time
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from aiohttp import web
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

import bot as music

PATH = "/telegram"
LOGGER = logging.getLogger(__name__)

def webhook_secret(token: str) -> str:
    return hmac.new(token.encode(), b"music-bot-render-webhook-v1", hashlib.sha256).hexdigest()

async def health(_):
    return web.Response(text="OK")

def build_app(*, token=None, public_url=None):
    app = web.Application(client_max_size=1024 * 1024)
    app.router.add_get("/healthz", health)
    if not token:
        LOGGER.info("Awaiting BOT_TOKEN in Render environment")
        return app
    public_url = (public_url or "").rstrip("/")
    url = urlsplit(public_url)
    if url.scheme != "https" or not url.netloc or url.path or url.query or url.fragment:
        raise ValueError("RENDER_EXTERNAL_URL must be the HTTPS origin of this service")
    secret = webhook_secret(token)
    raw_ids = os.getenv("ALLOWED_USER_IDS", "").strip()
    music.ALLOWED_USERS = {int(part.strip()) for part in raw_ids.split(",")} if raw_ids else None
    api = Bot(token, session=AiohttpSession(timeout=90))
    dp = music.dp

    async def configure_webhook(_: web.Application):
        try:
            success = await api.set_webhook(
                url=public_url + PATH, secret_token=secret,
                allowed_updates=dp.resolve_used_update_types(),
                max_connections=4, request_timeout=20,
            )
        except Exception as exc:
            LOGGER.error("Telegram webhook could not be registered (%s)", type(exc).__name__)
            raise RuntimeError("Telegram webhook registration failed; check BOT_TOKEN") from None
        if not success:
            raise RuntimeError("Telegram did not accept the webhook")
        LOGGER.info("Telegram webhook registered")
        try:
            profile = await api.get_me(request_timeout=5)
            LOGGER.info("Telegram bot public profile: id=%s username=@%s", profile.id, profile.username)
        except Exception as exc:
            LOGGER.info("Telegram bot profile unavailable (%s)", type(exc).__name__)

    app.on_startup.append(configure_webhook)
    # One-time production check with the upstream downloader's own test clip.
    if os.getenv("RENDER") == "true" and time.time() < 1796979882:
        async def probe_audio():
            try:
                with TemporaryDirectory(prefix="musicbot-probe-") as directory:
                    await asyncio.wait_for(music.youtube.download("BaW_jenozKc", directory), 35)
                LOGGER.info("MP3 probe: conversion successful")
            except music.youtube.MediaError:
                LOGGER.warning("MP3 probe: media error (see downloader status)")
            except Exception as exc:
                LOGGER.warning("MP3 probe: %s", type(exc).__name__)

        async def probe_lifecycle(_):
            task = asyncio.create_task(probe_audio())
            yield
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        app.cleanup_ctx.append(probe_lifecycle)
    SimpleRequestHandler(dispatcher=dp, bot=api, handle_in_background=True,
                         secret_token=secret).register(app, path=PATH)
    setup_application(app, dp, bot=api)
    return app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(
        build_app(token=os.getenv("BOT_TOKEN", "").strip(),
                  public_url=os.getenv("RENDER_EXTERNAL_URL")),
        host="0.0.0.0", port=int(os.getenv("PORT", "10000")), access_log=None,
    )
