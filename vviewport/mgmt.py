"""HTTPS management API on port 8080, the way Protect expects a Viewport to answer.

Protect calls POST /api/adopt here when you press Adopt. Every POST carries username and password
in the JSON body. Shapes follow Silvenga/unifi-viewport-sdk spec/viewport-management.md.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import time
from typing import Awaitable, Callable, Optional

from aiohttp import web

from .state import State

LOG = logging.getLogger(__name__)


class ManagementServer:
    def __init__(
        self,
        *,
        state: State,
        info: Callable[[], dict],
        status: Callable[[], dict],
        on_adopt: Callable[[], Awaitable[None]],
        on_reboot: Callable[[], Awaitable[None]],
        on_factory_reset: Callable[[], Awaitable[None]],
        on_volume: Callable[[int], None],
        allowed_hosts: list[str],
        port: int = 8080,
        ssl_context=None,
    ) -> None:
        self.state = state
        self.info = info
        self.status = status
        self.on_adopt = on_adopt
        self.on_reboot = on_reboot
        self.on_factory_reset = on_factory_reset
        self.on_volume = on_volume
        self.allowed_hosts = [h for h in allowed_hosts if h]
        self.port = port
        self.ssl_context = ssl_context
        self._runner: Optional[web.AppRunner] = None
        self.app = web.Application(client_max_size=1024 * 1024)
        r = self.app.router
        r.add_post("/api/adopt", self.adopt)
        r.add_post("/api/info", self.api_info)
        r.add_post("/api/settings", self.settings)
        r.add_post("/api/version", self.version)
        r.add_post("/api/services", self.services)
        r.add_post("/api/reboot", self.reboot)
        r.add_post("/api/reset_image", self.reset_image)
        r.add_post("/api/set_inform", self.set_inform)
        for path in ("/api/support", "/api/snapshot", "/api/update_fw", "/api/anrtrace",
                     "/api/displayPlaybackMeasurements"):
            r.add_post(path, self.not_supported)
        r.add_get("/api/v2/status", self.v2_status)

    # ---------------------------------------------------------------- helpers
    async def _auth(self, request: web.Request) -> dict:
        try:
            body = await request.json(loads=json.loads)
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest(text="bad json")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="bad json")
        if not self.state.check_password(body.get("username"), body.get("password")):
            LOG.warning("Rejected %s from %s: wrong credentials", request.path, request.remote)
            raise web.HTTPUnauthorized()
        return body

    def _peer_allowed(self, remote: Optional[str]) -> bool:
        if not self.allowed_hosts:
            return True
        allowed = set()
        for host in self.allowed_hosts:
            try:
                allowed.update(info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET))
            except OSError:
                allowed.add(host)
        return remote in allowed

    # ---------------------------------------------------------------- endpoints
    async def adopt(self, request: web.Request) -> web.Response:
        body = await self._auth(request)
        remote = request.remote or ""
        if not self._peer_allowed(remote):
            LOG.warning("Adoption from %s refused: not in controller.host / allowed_peers", remote)
            raise web.HTTPForbidden()
        hosts = body.get("hosts")
        token = body.get("token")
        if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) for h in hosts):
            raise web.HTTPBadRequest(text="hosts missing")
        if not isinstance(token, str) or not token:
            raise web.HTTPBadRequest(text="token missing")
        auth = (body.get("device") or {}).get("auth") if isinstance(body.get("device"), dict) else None
        if isinstance(auth, dict):
            self._apply_auth(auth)
        hosts = reorder_hosts(hosts, remote)
        self.state.store_adoption(
            hosts=hosts, token=token, protocol=str(body.get("protocol") or "wss"),
            nvr=str(body.get("nvr") or "UNKNOWN"), console_id=body.get("consoleId"),
            console_name=body.get("consoleName"),
        )
        LOG.info("Adoption request from %s (%s, console %s). Connecting to %s",
                 remote, body.get("nvr"), body.get("consoleName"), hosts[0])
        await self.on_adopt()
        return web.Response(text="Success", content_type="text/plain")

    async def set_inform(self, request: web.Request) -> web.Response:
        body = await self._auth(request)
        url = body.get("inform_url")
        if not isinstance(url, str) or "//" not in url:
            raise web.HTTPBadRequest(text="inform_url missing")
        host = url.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0]
        self.state.set(hosts=[f"{host}:7442"])
        await self.on_adopt()
        return web.Response(text="Success", content_type="text/plain")

    async def api_info(self, request: web.Request) -> web.Response:
        await self._auth(request)
        return web.json_response(self.info())

    async def version(self, request: web.Request) -> web.Response:
        await self._auth(request)
        info = self.info()
        return web.json_response({"apk": info["sw_version"], "version": info["version"], "codename": "vviewport"})

    async def services(self, request: web.Request) -> web.Response:
        await self._auth(request)
        return web.json_response({"tv": True})

    async def settings(self, request: web.Request) -> web.Response:
        body = await self._auth(request)
        device = body.get("device")
        if isinstance(device, dict):
            if isinstance(device.get("auth"), dict):
                self._apply_auth(device["auth"])
            if isinstance(device.get("volume"), int):
                self.on_volume(device["volume"])
            # wifi, net and adb are ignored on purpose: this box's network is managed by its OS.
        return web.Response(status=200)

    async def reboot(self, request: web.Request) -> web.Response:
        await self._auth(request)
        await self.on_reboot()
        return web.Response(status=200)

    async def reset_image(self, request: web.Request) -> web.Response:
        await self._auth(request)
        await self.on_factory_reset()
        return web.Response(status=200)

    async def not_supported(self, request: web.Request) -> web.Response:
        await self._auth(request)
        LOG.info("%s is not supported by this virtual Viewport", request.path)
        return web.Response(status=200)

    async def v2_status(self, request: web.Request) -> web.Response:
        return web.json_response(self.status())

    def _apply_auth(self, auth: dict) -> None:
        user, old, new = auth.get("username"), auth.get("passwordOld"), auth.get("passwordNew")
        if not all(isinstance(v, str) for v in (user, old, new)) or not new:
            return
        if self.state.check_password(user, old):
            self.state.set_password(user, new)
            LOG.info("Device password changed by the controller")

    # ---------------------------------------------------------------- lifecycle
    async def start(self, host: str = "0.0.0.0") -> None:
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, self.port, ssl_context=self.ssl_context, reuse_address=True)
        await site.start()
        LOG.info("Management API listening on https://%s:%d", host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()


def reorder_hosts(hosts: list[str], remote: str) -> list[str]:
    """Put the host that matches the caller's IP first, then private addresses, like the real device."""
    def key(h: str) -> tuple[int, int]:
        ip = h.rsplit(":", 1)[0].strip("[]")
        match = 0 if ip == remote else 1
        try:
            private = 0 if ipaddress.ip_address(ip).is_private else 1
        except ValueError:
            private = 1
        return (match, private)
    return sorted(hosts, key=key)


def build_info(mac: str, model: str, version: str, started: float, link_speed: int) -> dict:
    return {
        "mac": mac,
        "type": model,
        "version": version,
        "sw_version": f"up-viewport-{version}",
        "uptime": int(time.monotonic() - started),
        "network": {"linkSpeedMbps": link_speed},
    }
