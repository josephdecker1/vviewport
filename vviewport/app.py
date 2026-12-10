"""Wires the parts together and runs until stopped."""

from __future__ import annotations

import asyncio
import logging
import signal
import time

from . import discovery, player
from .apisource import ProtectApi
from .config import (Config, default_interface, interface_ip, interface_mac, link_speed_mbps,
                     normalize_mac)
from .control import Callbacks, ControlClient, Identity
from .display import Wall
from .mgmt import ManagementServer, build_info
from .state import State
from .tls import client_context, ensure_certificate, server_context

LOG = logging.getLogger(__name__)

EXIT_RESTART = 75  # systemd restarts the service; used for "reboot" and "factory reset" from Protect


class App:
    def __init__(self, cfg: Config, make_player=None) -> None:
        self.cfg = cfg
        self.make_player = make_player
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_event = asyncio.Event()
        self.exit_code = 0
        self.started = time.monotonic()

    def request_stop(self) -> None:
        """Stop from another thread."""
        if self.loop is None:
            self.stop_event.set()  # run() has not started yet
        elif not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.stop_event.set)

    async def run(self) -> int:
        loop = self.loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.stop_event.set)
            except (NotImplementedError, ValueError, RuntimeError):
                pass  # not the main thread: the window handles signals
        width, height = player.screen_size(self.cfg.display)
        make_player = self.make_player or player.factory(self.cfg.display)
        if self.cfg.mode == "api":
            return await self._run_api(width, height, make_player)
        return await self._run_adopt(width, height, make_player)

    async def _run_api(self, width, height, make_player) -> int:
        api = ProtectApi(self.cfg.api, self.cfg.display.rtsps)
        wall = Wall(self.cfg.display, width, height, make_player, api.resolver)
        task = asyncio.create_task(api.run(wall))
        await self.stop_event.wait()
        task.cancel()
        await wall.clear()
        return 0

    async def _run_adopt(self, width, height, make_player) -> int:
        dev = self.cfg.device
        iface = dev.interface or default_interface()
        ip = dev.ip or interface_ip(iface)
        mac = normalize_mac(dev.mac or interface_mac(iface) or "02:00:00:00:00:01")
        state = State(self.cfg.state_path)
        cert, key = ensure_certificate(self.cfg.state_path, ip)
        LOG.info("Virtual Viewport %s on %s (%s), adopted=%s", mac, ip, iface, state.adopted)

        def info() -> dict:
            return build_info(mac, dev.model, dev.firmware_version, self.started, link_speed_mbps(iface))

        control: ControlClient

        async def resolve(camera: str, channel: int) -> str:
            res = await control.get_stream_alias(camera, channel)
            url = res.get("rtspUrl")
            if not url:
                raise RuntimeError(f"Protect gave no RTSP URL (got {sorted(res)})")
            return str(url)

        wall = Wall(self.cfg.display, width, height, make_player, resolve)

        async def reboot() -> None:
            LOG.warning("Protect asked for a reboot. Restarting the service (the computer stays up)")
            self.exit_code = EXIT_RESTART
            self.stop_event.set()

        async def factory_reset() -> None:
            LOG.warning("Protect asked for a factory reset. Forgetting the adoption")
            state.factory_reset()
            self.exit_code = EXIT_RESTART
            self.stop_event.set()

        def on_configure(body: dict) -> None:
            asyncio.create_task(wall.apply(body))

        control = ControlClient(
            state=state,
            ident=Identity(mac=mac, ip=ip, model=dev.model, sysid=dev.sysid,
                           firmware_version=dev.firmware_version, guid=dev.guid),
            ssl_context=client_context(cert, key),
            callbacks=Callbacks(
                info=info, link_speed=lambda: link_speed_mbps(iface), on_configure=on_configure,
                on_camera_update=wall.camera_update, on_volume=wall.set_volume,
                on_reboot=reboot, on_factory_reset=factory_reset,
            ),
        )

        ident = discovery.Identity(
            mac=mac, ip=ip, firmware_string=dev.firmware_string, hostname=dev.hostname,
            platform=dev.model, sysid=dev.sysid, anonymous_id=state.anonymous_id, guid=dev.guid,
            started=self.started, adopted=lambda: state.adopted,
            controller_id_hex=lambda: state.controller_id_hex,
        )
        announce = (self.cfg.controller.host, self.cfg.controller.announce_port) \
            if self.cfg.controller.host and self.cfg.controller.announce_port else None
        disc = discovery.DiscoveryService(ident, dev.discovery_port, announce)

        async def adopted_now() -> None:
            control.restart()

        def status() -> dict:
            return {
                "mac": mac, "ip": ip, "adopted": state.adopted, "console": state.get("consoleName"),
                "connected": control.connected, "controller": control.connected_host,
                "uptime": int(time.monotonic() - self.started), "discovery": disc.stats(),
                "screen": f"{width}x{height}", "tiles": wall.summary(),
            }

        mgmt = ManagementServer(
            state=state, info=info, status=status, on_adopt=adopted_now, on_reboot=reboot,
            on_factory_reset=factory_reset, on_volume=wall.set_volume,
            allowed_hosts=[self.cfg.controller.host, *self.cfg.controller.allowed_peers],
            port=dev.mgmt_port, ssl_context=server_context(cert, key),
        )
        await disc.start()
        await mgmt.start()
        control.start()
        await self.stop_event.wait()
        LOG.info("Stopping")
        await control.stop()
        await mgmt.stop()
        await disc.stop()
        await wall.clear()
        return self.exit_code
