"""Fallback mode: no adoption. Log in to Protect with a local user, read a live view, play its RTSP streams.

Uses the same private API the Protect web app uses (/api/auth/login and /proxy/protect/api/bootstrap),
as documented by hjdhjd/unifi-protect. Each camera channel you want shown needs RTSP turned on
in Protect (camera settings, Advanced, RTSP).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
from pathlib import Path
from typing import Optional

import aiohttp

from .config import ApiSourceConfig

LOG = logging.getLogger(__name__)


class ProtectApi:
    def __init__(self, cfg: ApiSourceConfig, rtsps: bool) -> None:
        if not cfg.host or not cfg.username or not cfg.password_file:
            raise ValueError("api mode needs api.host, api.username and api.password_file")
        self.cfg = cfg
        self.rtsps = rtsps
        self.base = cfg.host if cfg.host.startswith("https://") else f"https://{cfg.host}"
        self.host = self.base.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0]
        self.csrf: Optional[str] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.aliases: dict[str, dict[int, str]] = {}
        self._ssl: ssl.SSLContext | bool = True
        if not cfg.verify_tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self._ssl = ctx

    def _password(self) -> str:
        return Path(self.cfg.password_file).read_text().strip()

    async def _login(self) -> None:
        assert self.session is not None
        async with self.session.get(self.base + "/", ssl=self._ssl) as resp:
            self.csrf = resp.headers.get("x-csrf-token") or self.csrf
        headers = {"x-csrf-token": self.csrf} if self.csrf else {}
        body = {"username": self.cfg.username, "password": self._password(), "rememberMe": True, "token": ""}
        async with self.session.post(self.base + "/api/auth/login", json=body, headers=headers, ssl=self._ssl) as resp:
            if resp.status != 200:
                raise RuntimeError(f"login failed: HTTP {resp.status}. Check the user is a local Protect user "
                                   "without two-factor sign-in")
            self.csrf = resp.headers.get("x-updated-csrf-token") or resp.headers.get("x-csrf-token") or self.csrf
        LOG.info("Logged in to %s as %s", self.host, self.cfg.username)

    async def bootstrap(self) -> dict:
        assert self.session is not None
        for attempt in range(2):
            headers = {"x-csrf-token": self.csrf} if self.csrf else {}
            async with self.session.get(self.base + "/proxy/protect/api/bootstrap", headers=headers,
                                        ssl=self._ssl) as resp:
                if resp.status in (401, 403) and attempt == 0:
                    await self._login()
                    continue
                if resp.status != 200:
                    raise RuntimeError(f"bootstrap failed: HTTP {resp.status}")
                self.csrf = resp.headers.get("x-updated-csrf-token") or self.csrf
                return await resp.json(content_type=None)
        raise RuntimeError("bootstrap failed after login")

    def build(self, boot: dict) -> dict:
        """Make a configure-shaped dict from bootstrap, and remember each channel's RTSP alias."""
        views = [v for v in boot.get("liveviews") or [] if isinstance(v, dict)]
        if not views:
            raise RuntimeError("this user can see no live views")
        want = self.cfg.liveview.strip().lower()
        view = None
        if want:
            view = next((v for v in views if str(v.get("name", "")).lower() == want), None)
            if view is None:
                names = ", ".join(str(v.get("name")) for v in views)
                raise RuntimeError(f"live view {self.cfg.liveview!r} not found. Found: {names}")
        else:
            me = boot.get("authUserId")
            view = (next((v for v in views if v.get("isDefault") and v.get("owner") == me), None)
                    or next((v for v in views if v.get("isDefault")), None) or views[0])
        cams = [c for c in boot.get("cameras") or [] if isinstance(c, dict) and c.get("id")]
        self.aliases = {}
        for c in cams:
            per = {}
            for ch in c.get("channels") or []:
                if isinstance(ch, dict) and ch.get("isRtspEnabled") and ch.get("rtspAlias"):
                    per[int(ch.get("id", 0))] = str(ch["rtspAlias"])
            self.aliases[c["id"]] = per
        return {"name": "api", "liveview": view, "cameras": cams}

    def url(self, camera: str, channel: int) -> str:
        per = self.aliases.get(camera) or {}
        if not per:
            raise RuntimeError("RTSP is off for every stream of this camera. Turn it on in Protect")
        order = sorted(per, key=lambda c: (c < channel, abs(c - channel)))
        alias = per[order[0]]
        if self.rtsps:
            return f"rtsps://{self.host}:7441/{alias}?enableSrtp"
        return f"rtsp://{self.host}:7447/{alias}"

    async def resolver(self, camera: str, channel: int) -> str:
        return self.url(camera, channel)

    async def run(self, wall) -> None:
        jar = aiohttp.CookieJar(unsafe=True)
        timeout = aiohttp.ClientTimeout(total=30)
        last = None
        async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout) as session:
            self.session = session
            while True:
                try:
                    if self.csrf is None:
                        await self._login()
                    configure = self.build(await self.bootstrap())
                    digest = hashlib.sha256(json.dumps(
                        [configure["liveview"], self.aliases,
                         [(c["id"], c.get("name"), c.get("videoCodec"), c.get("channels")) for c in configure["cameras"]]],
                        sort_keys=True, default=str).encode()).hexdigest()
                    if digest != last:
                        LOG.info("Showing live view %r", configure["liveview"].get("name"))
                        await wall.apply(configure)
                        last = digest
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("Protect API: %s", exc)
                    self.csrf = None
                await asyncio.sleep(max(10, self.cfg.poll_seconds))
