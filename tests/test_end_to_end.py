"""Discovery -> /api/adopt -> UCP4 main and updates channels -> tiles, against FakeProtect."""

import asyncio
import json
import socket
import ssl

import aiohttp
import pytest

from vviewport import control
from vviewport.app import App
from vviewport.config import Config
from vviewport.discovery import QUERY, parse_tlvs
from vviewport.player import LogPlayer
from vviewport.state import State

from fake_controller import CAM_A, CAM_B, CAM_C, FakeProtect


def free_port(kind=socket.SOCK_STREAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def until(cond, timeout=10.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.05)


def discover(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2)
    s.sendto(QUERY, ("127.0.0.1", port))
    data, _ = s.recvfrom(4096)
    return dict(parse_tlvs(data))


@pytest.mark.asyncio
async def test_full_adoption(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "RETRY_SECONDS", 0.2)
    LogPlayer.history.clear()
    protect = FakeProtect(layout=4)
    await protect.start()

    cfg = Config()
    cfg.state_dir = str(tmp_path)
    cfg.device.ip = "127.0.0.1"
    cfg.device.mac = "02:11:22:33:44:55"
    cfg.device.mgmt_port = free_port()
    cfg.device.discovery_port = free_port(socket.SOCK_DGRAM)
    cfg.display.backend = "log"
    cfg.display.width, cfg.display.height = 1920, 1080
    app = App(cfg)
    task = asyncio.create_task(app.run())
    await asyncio.sleep(0.5)

    # 1. Discovery says: Viewport, not adopted.
    tl = await asyncio.get_running_loop().run_in_executor(None, discover, cfg.device.discovery_port)
    assert tl[0x0C] == b"UP Viewport" and tl[0x17] == b"\x00\x00\x00\x01" and 0x26 not in tl

    # 2. Protect presses Adopt.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    url = f"https://127.0.0.1:{cfg.device.mgmt_port}/api/adopt"
    body = {"username": "ubnt", "password": "ubnt", "hosts": [f"127.0.0.1:{protect.port}"],
            "token": "HiCnv4x4OYoN4wb446C2QbIbPPIWpLOk", "protocol": "wss", "mode": 0, "nvr": "UNVR4",
            "controller": "Protect", "consoleId": "53540ea4-b520-512c-af90-ef08f10eb2aa", "consoleName": "UNVR"}
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json={**body, "password": "wrong"}, ssl=ctx) as r:
            assert r.status == 401
        async with s.post(url, json=body, ssl=ctx) as r:
            assert r.status == 200 and await r.text() == "Success"

    # 3. Device connects with the token and the Viewport headers.
    await until(lambda: protect.connections)
    h = protect.connections[0]
    assert h["sec-websocket-protocol"] == "ucp4"
    assert h["x-token"] == body["token"] and h["x-adopted"] == "false"
    assert h["x-type"] == "UP Viewport" and h["x-sysid"] == "0xe980" and h["x-ident"] == "021122334455"
    assert h["x-mode"] == "0" and h["x-version"] == "v1.4.33" and "x-guid" in h

    # 4. Device answers getInfo/networkStatus, asks getConsoleInfo, then asks stream aliases.
    await until(lambda: len(LogPlayer.history) >= 3)
    responses = [m for m in protect.received if m.type == "response"]
    assert any(m.json_body().get("type") == "UP Viewport" for m in responses)
    assert any("linkSpeedMbps" in m.json_body() for m in responses)
    assert any(m.type == "request" and m.action == "getConsoleInfo" for m in protect.received)
    await until(lambda: protect.logs)
    assert "onConfigure: count=4" in protect.logs[0]
    shown = {(tile, url) for tile, url, _ in LogPlayer.history}
    # Tile 1 at 960 px wide gets Medium (1280 wide); 4 tiles at 1280x720x30 fits the Pi 3 budget? No:
    # budget 62M px/s < 3 x 27.6M, so the costliest tiles drop to Low until it fits.
    assert {t for t, _ in shown} == {0, 1, 2}
    assert all(u.startswith("rtsp://127.0.0.1:7447/") for _, u in shown)

    st = State(tmp_path)
    assert st.adopted and st.check_password("ui", "s3cret-pass") and not st.check_password("ui", "ui")

    # 5. Updates channel opens with lastUpdateId and no x-guid.
    await asyncio.wait_for(protect.updates_open.wait(), 5)
    u = protect.update_connections[0]
    assert u["query"]["lastUpdateId"] == "53704449-963a-4ab6-afc8-a7a88b3946db"
    assert "x-guid" not in u and u["sec-websocket-protocol"] == "updates"

    # 6. Motion on Yard switches the motion slot (tile 3) to Yard.
    before = len(LogPlayer.history)
    await protect.push_motion(CAM_C, 10**13)
    await until(lambda: any(t == 2 and CAM_C[-4:] in u for t, u, _ in LogPlayer.history[before:]))

    # 7. Discovery now says adopted, with the console id.
    tl = await asyncio.get_running_loop().run_in_executor(None, discover, cfg.device.discovery_port)
    assert tl[0x17] == b"\x00\x00\x00\x00" and tl[0x26].hex() == "53540ea4b520512caf90ef08f10eb2aa"

    # 8. Reconnect after a drop: adopted=true, no token.
    await protect.main_ws.close()
    await until(lambda: len(protect.connections) >= 2)
    h2 = protect.connections[1]
    assert h2["x-adopted"] == "true" and "x-token" not in h2

    app.stop_event.set()
    assert await asyncio.wait_for(task, 10) == 0
    await protect.stop()
