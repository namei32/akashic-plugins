"""Minimal install metadata for the existing Web chat; no second client or worker."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
import socket

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse

from agent.plugin_composition import Context
from core.common.unix_socket import prepare_unix_socket, socket_alias_path
from plugins.ui.contract import UI

api_version = 3
name = "mobile_pwa"
version = "0.1.3"
desc = "保留现有聊天的手机PWA清单与图标；不显示安装导航、不申请设备权限"
inject = (UI,)


class _Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    @contextmanager
    def capture_signals(self):
        # The host owns process signals; this listener belongs to its Effect.
        yield

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets)
        self.ready.set()


async def apply(ctx: Context) -> None:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    assets = Path(__file__).with_name("icons")
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    @app.get("/mobile-pwa/install/avatar-39e1ec2c")
    async def install_page():
        return FileResponse(Path(__file__).with_name("install.html"), media_type="text/html", headers={
            **headers,
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
        })

    @app.get("/mobile-pwa/install.css")
    async def install_styles():
        return FileResponse(Path(__file__).with_name("install.css"), media_type="text/css", headers=headers)

    @app.get("/mobile-pwa/install.js")
    async def install_script():
        return FileResponse(Path(__file__).with_name("install.js"), media_type="application/javascript", headers=headers)

    @app.get("/mobile-pwa/manifest.webmanifest")
    async def manifest():
        return JSONResponse({
            "id": "/mobile-pwa/application",
            "name": "Akashic · 啾啾",
            "short_name": "Akashic",
            "description": "原来的 Akashic 聊天页面；需要服务器在线。",
            "lang": "zh-CN",
            "start_url": "/chat/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#f6f3eb",
            "theme_color": "#f6f3eb",
            "prefer_related_applications": False,
            "icons": [{"src": f"/mobile-pwa/icons/avatar-39e1ec2c/{size}.png", "sizes": f"{size}x{size}",
                       "type": "image/png", "purpose": "any"} for size in (192, 512)],
        }, media_type="application/manifest+json", headers=headers)

    @app.get("/mobile-pwa/icons/{size}.png")
    @app.get("/mobile-pwa/icons/avatar-39e1ec2c/{size}.png")
    async def icon(size: int):
        if size not in (192, 512):
            raise HTTPException(404, "Unknown icon")
        return FileResponse(assets / f"{size}.png", media_type="image/png", headers=headers)

    # Only this plugin's data directory owns the socket. No TCP port is opened.
    path = socket_alias_path(ctx.data_root, "pwa.sock")
    server = _Server(uvicorn.Config(app, log_level="warning", lifespan="off", timeout_graceful_shutdown=5))

    def setup():
        prepare_unix_socket(path)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(path))
            listener.setblocking(False)
        except BaseException:
            listener.close()
            raise
        task = asyncio.create_task(server.serve(sockets=[listener]), name="mobile-pwa-resources")

        async def close():
            server.should_exit = True
            try:
                await task
            finally:
                listener.close()
                path.unlink(missing_ok=True)
        return close

    await ctx.effect(setup, label="mobile-pwa.listener")
    ready = asyncio.create_task(server.ready.wait())
    try:
        await asyncio.wait_for(ready, 10)
    finally:
        if not ready.done():
            ready.cancel()
    await ctx.endpoint("resources", protocol="http+unix", address=str(path), routes=("/mobile-pwa",))
    _ = await ctx.require(UI).register(ctx, web="web_module.js")
