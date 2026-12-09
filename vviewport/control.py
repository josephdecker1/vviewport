"""UCP4 client: the Viewport's two WebSocket channels to Protect on port 7442.

Main channel (subprotocol "ucp4"): Protect sends getInfo, networkStatus, changeUserPassword,
configure and enableUpdatesChannel. The device asks getConsoleInfo and getStreamAlias.
Updates channel (subprotocol "updates"): Protect pushes camera changes.
Message shapes follow Silvenga/unifi-viewport-sdk spec/ucp4.md. The connection pattern
(aiohttp, client certificate, pinned server certificate) follows seeARMS/keystone.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import aiohttp

from . import ucp4
from .state import State
from .tls import check_pin, peer_der

LOG = logging.getLogger(__name__)

RETRY_SECONDS = 5
PIN_MISMATCH_RETRY_SECONDS = 60
REQUEST_TIMEOUT = 10
PING_SECONDS = 15


class RequestError(RuntimeError):
    pass


@dataclass
class Identity:
    mac: str
    ip: str
    model: str
    sysid: int
    firmware_version: str
    guid: str


@dataclass
class Callbacks:
    info: Callable[[], dict]
    link_speed: Callable[[], int]
    on_configure: Callable[[dict], None]
    on_camera_update: Callable[[str, dict], None]
    on_volume: Callable[[int], None]
    on_reboot: Callable[[], Awaitable[None]]
    on_factory_reset: Callable[[], Awaitable[None]]
    on_connected: Callable[[bool], None] = lambda up: None


def _ws_url(host: str, query: str = "") -> str:
    host = host.strip()
    if host.startswith("wss://"):
        host = host[6:]
    host = host.rstrip("/")
    if ":" not in host.rsplit("]", 1)[-1]:
        host += ":7442"
    return f"wss://{host}/{query}"


class ControlClient:
    def __init__(self, *, state: State, ident: Identity, ssl_context, callbacks: Callbacks) -> None:
        self.state = state
        self.ident = ident
        self.ssl = ssl_context
        self.cb = callbacks
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._pending: dict[str, asyncio.Future] = {}
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._updates_task: Optional[asyncio.Task] = None
        self._conn_task: Optional[asyncio.Task] = None
        self._last_update_id: Optional[str] = state.get("lastUpdateId")
        self._update_dirty = False
        self._send_lock = asyncio.Lock()
        self.connected = False
        self.connected_host: Optional[str] = None
        self._stopping = False

    # ---------------------------------------------------------------- public
    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="ucp4-main")

    async def stop(self) -> None:
        self._stopping = True
        for t in (self._task, self._conn_task, self._updates_task):
            if t:
                t.cancel()
        for t in (self._task, self._conn_task, self._updates_task):
            if t:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

    def restart(self) -> None:
        """Drop the current connection and connect again with the stored hosts (after /api/adopt)."""
        if self._conn_task:
            self._conn_task.cancel()
        self._wake.set()

    async def get_stream_alias(self, camera: str, channel: int) -> dict:
        """Ask Protect for a stream of one camera channel. Falls back to channel 0, the only one seen in captures."""
        try:
            return await self.request("getStreamAlias", {"camera": camera, "channel": channel, "type": "ubv"})
        except RequestError as exc:
            if channel == 0:
                raise
            LOG.warning("getStreamAlias channel %d for %s failed (%s), trying channel 0", channel, camera, exc)
            return await self.request("getStreamAlias", {"camera": camera, "channel": 0, "type": "ubv"})

    async def request(self, action: str, body: Optional[dict] = None, timeout: float = REQUEST_TIMEOUT) -> dict:
        ws = self._ws
        if ws is None or ws.closed:
            raise RequestError("not connected")
        rid, frame = ucp4.request(action, body or {})
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send(ws, frame)
            msg: ucp4.Message = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise RequestError(f"{action} timed out") from None
        except ConnectionError as exc:
            raise RequestError(str(exc)) from None
        finally:
            self._pending.pop(rid, None)
        err = msg.header.get("error") or ""
        code = msg.header.get("errorCode") or 0
        if err or code:
            raise RequestError(f"{action}: {err or 'error'} ({code})")
        return msg.json_body()

    async def send_log(self, text: str) -> None:
        ws = self._ws
        if ws is not None and not ws.closed:
            await self._send(ws, ucp4.log(f"I/VirtualViewport({os.getpid():5d}): {text}"))

    # ---------------------------------------------------------------- internals
    def _headers(self, updates: bool) -> dict:
        adopted = self.state.adopted
        h = {
            "x-ident": self.ident.mac,
            "x-mode": "0",
            "x-type": self.ident.model,
            "x-sysid": f"0x{self.ident.sysid:04x}",
            "x-version": f"v{self.ident.firmware_version}",
            "x-device-id": self.state.anonymous_id,
            "x-ip": self.ident.ip,
            "x-adopted": "true" if adopted else "false",
            "User-Agent": "okhttp/4.12.0",
        }
        if not updates:
            h["x-guid"] = self.ident.guid
        if not adopted and self.state.token:
            h["x-token"] = self.state.token
        return h

    async def _send(self, ws: aiohttp.ClientWebSocketResponse, frame: bytes) -> None:
        async with self._send_lock:
            await ws.send_bytes(frame)

    async def _run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=None, connect=5, sock_connect=5, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                hosts = self.state.hosts
                if not hosts:
                    LOG.info("Not adopted yet. Waiting for Protect to call /api/adopt")
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                for host in hosts:
                    self._wake.clear()
                    self._conn_task = asyncio.create_task(self._connect(session, host))
                    try:
                        delay = await self._conn_task
                    except asyncio.CancelledError:
                        if self._stopping:
                            raise
                        delay = 0  # restart() was called
                    except Exception as exc:  # noqa: BLE001 - keep retrying whatever happens
                        LOG.warning("Connection to %s failed: %s", host, exc)
                        delay = RETRY_SECONDS
                    finally:
                        self._conn_task = None
                    if delay == 0:
                        break  # start over with the (maybe new) host list
                    try:
                        await asyncio.wait_for(self._wake.wait(), delay)
                        break
                    except asyncio.TimeoutError:
                        pass

    async def _connect(self, session: aiohttp.ClientSession, host: str) -> int:
        url = _ws_url(host)
        LOG.info("Connecting to %s (adopted=%s)", url, self.state.adopted)
        ws = await session.ws_connect(
            url, protocols=("ucp4",), headers=self._headers(updates=False), ssl=self.ssl,
            heartbeat=PING_SECONDS, max_msg_size=64 * 1024 * 1024, compress=15,
        )
        try:
            ok, pin = check_pin(self.state.get("controllerPin"), peer_der(ws))
            if not ok:
                LOG.error("Protect's certificate changed since adoption. Refusing to connect. "
                          "Run 'vviewport forget-pin' if you replaced the console.")
                return PIN_MISMATCH_RETRY_SECONDS
            if pin:
                self.state.set(controllerPin=pin)
            self._ws = ws
            self.connected = True
            self.connected_host = host
            self.cb.on_connected(True)
            LOG.info("Connected to Protect at %s", host)
            console = asyncio.create_task(self._ask_console_info())
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        await self._on_frame(msg.data)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        LOG.debug("Ignoring text frame: %.200s", msg.data)
                    elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                        break
            finally:
                console.cancel()
            LOG.warning("Protect closed the connection (code %s)", ws.close_code)
            return RETRY_SECONDS
        finally:
            self._ws = None
            self.connected = False
            self.connected_host = None
            self.cb.on_connected(False)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("connection lost"))
            self._pending.clear()
            if self._updates_task:
                self._updates_task.cancel()
                self._updates_task = None
            self._flush_update_id()
            if not ws.closed:
                await ws.close()

    async def _ask_console_info(self) -> None:
        try:
            info = await self.request("getConsoleInfo")
            if info.get("consoleId"):
                self.state.set(consoleId=info.get("consoleId"), consoleName=info.get("consoleName"))
            LOG.info("Console: %s (%s)", info.get("consoleName"), info.get("consoleId"))
        except RequestError as exc:
            LOG.warning("getConsoleInfo failed: %s", exc)

    async def _on_frame(self, data: bytes) -> None:
        try:
            msgs = ucp4.decode_all(data)
        except ucp4.UCP4Error as exc:
            LOG.warning("Bad UCP4 frame: %s", exc)
            return
        for msg in msgs:
            kind = msg.type
            if kind == "response":
                fut = self._pending.get(msg.id)
                if fut and not fut.done():
                    fut.set_result(msg)
            elif kind == "request":
                asyncio.create_task(self._handle_request(msg))
            elif kind == "event":
                LOG.info("Event from Protect: %s", msg.header.get("name"))
            else:
                LOG.debug("Ignoring message type %r", kind)

    async def _handle_request(self, msg: ucp4.Message) -> None:
        action = msg.action
        ws = self._ws
        after: Optional[Callable[[], Awaitable[None]]] = None
        try:
            body = msg.json_body() if isinstance(msg.body, dict) else {}
            result, after = await self._dispatch(action, body)
            frame = ucp4.response(msg.id, result)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Handling %s failed", action)
            frame = ucp4.response(msg.id, {}, error=str(exc) or "error", error_code=1)
        if ws is not None and not ws.closed:
            await self._send(ws, frame)
        if after:
            await after()

    async def _dispatch(self, action: str, body: dict) -> tuple[dict, Optional[Callable[[], Awaitable[None]]]]:
        if action == "getInfo":
            return self.cb.info(), None
        if action == "networkStatus":
            return {"linkSpeedMbps": self.cb.link_speed()}, None
        if action == "changeUserPassword":
            user, old, new = body.get("username"), body.get("passwordOld"), body.get("passwordNew")
            if isinstance(user, str) and isinstance(new, str) and new:
                if not self.state.check_password(user, old if isinstance(old, str) else ""):
                    LOG.info("changeUserPassword: old password did not match; taking the new one anyway "
                             "because the request came over the adopted channel")
                self.state.set_password(user, new)
            return {}, None
        if action == "configure":
            return {}, lambda: self._configured(body)
        if action == "enableUpdatesChannel":
            uri = body.get("uri")
            if isinstance(uri, str) and uri:
                if body.get("lastUpdateId"):
                    self._last_update_id = str(body["lastUpdateId"])
                if self._updates_task:
                    self._updates_task.cancel()
                self._updates_task = asyncio.create_task(self._updates(uri), name="ucp4-updates")
            return {}, None
        if action == "setVolume":
            vol = body.get("volume")
            if isinstance(vol, int):
                self.cb.on_volume(vol)
            return {}, None
        if action == "reboot":
            return {}, self.cb.on_reboot
        if action == "factoryReset":
            return {}, self.cb.on_factory_reset
        if action in ("updateFirmware", "updateSoftware", "supportInfo"):
            LOG.info("%s is not supported by this virtual Viewport; ignoring", action)
            return {}, None
        LOG.info("Unknown request %r; answering with an empty success", action)
        return {}, None

    async def _configured(self, body: dict) -> None:
        if not self.state.adopted:
            # Inferred: a configure push means Protect accepted the adoption. From now on we send
            # x-adopted: true and no x-token, as the real device does on later connections.
            self.state.set(adopted=True)
            LOG.info("Adopted by %s", self.state.get("consoleName") or "Protect")
        self.state.set(configure=body)
        liveview = body.get("liveview") or {}
        slots = liveview.get("slots") or []
        count = sum(len(s.get("cameras") or []) for s in slots if isinstance(s, dict))
        try:
            self.cb.on_configure(body)
        except Exception:  # noqa: BLE001
            LOG.exception("Applying the live view failed")
        await self.send_log(f"onConfigure: count={count}")

    # ---------------------------------------------------------------- updates channel
    async def _updates(self, uri: str) -> None:
        timeout = aiohttp.ClientTimeout(total=None, connect=5, sock_connect=5, sock_read=None)
        while True:
            query = f"?lastUpdateId={quote(self._last_update_id)}" if self._last_update_id else ""
            url = _ws_url(uri, query)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    ws = await session.ws_connect(
                        url, protocols=("updates",), headers=self._headers(updates=True), ssl=self.ssl,
                        heartbeat=PING_SECONDS, max_msg_size=16 * 1024 * 1024, compress=15,
                    )
                    ok, _ = check_pin(self.state.get("controllerPin"), peer_der(ws))
                    if not ok:
                        LOG.error("Updates channel: certificate does not match the pinned one")
                        await ws.close()
                        return
                    LOG.info("Updates channel open")
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            self._on_update(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                            break
                    LOG.info("Updates channel closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Updates channel failed: %s", exc)
            self._flush_update_id()
            # The real device does not retry this channel; it waits for the next main-channel reconnect.
            # We retry slowly so motion cycling keeps working on a long-lived main connection.
            await asyncio.sleep(30)

    def _on_update(self, data: bytes) -> None:
        try:
            msgs = ucp4.decode_all(data)
        except ucp4.UCP4Error as exc:
            LOG.debug("Bad update frame: %s", exc)
            return
        for msg in msgs:
            h = msg.header
            if h.get("newUpdateId"):
                self._last_update_id = str(h["newUpdateId"])
                self._update_dirty = True
            if h.get("action") == "update" and h.get("modelKey") == "camera" and h.get("id"):
                body = msg.body if isinstance(msg.body, dict) else {}
                try:
                    self.cb.on_camera_update(str(h["id"]), body)
                except Exception:  # noqa: BLE001
                    LOG.exception("Camera update failed")

    def _flush_update_id(self) -> None:
        if self._update_dirty and self._last_update_id:
            self.state.set(lastUpdateId=self._last_update_id)
            self._update_dirty = False
