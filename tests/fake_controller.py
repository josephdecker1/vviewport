"""A small stand-in for Protect's side of UCP4, built from the message shapes in the spec.

It is not Protect. It checks that our device speaks the protocol the way the captures show.
"""

from __future__ import annotations

import asyncio
import datetime
import ssl
import tempfile
from pathlib import Path

from aiohttp import WSMsgType, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from vviewport import ucp4

CAM_A = "65c5238f02ccde03e406583e"
CAM_B = "63406125012bbf03e70003f0"
CAM_C = "688e2bfe0165bd03e47c7518"


def camera(cid, name, codec="h264", mic=False):
    return {
        "id": cid, "type": "UVC G5 Bullet", "name": name, "state": "CONNECTED", "isMicEnabled": mic,
        "lastMotion": 1, "videoCodec": codec, "featureFlags": {"hasMic": mic},
        "channels": [
            {"id": 0, "name": "High", "enabled": True, "width": 2688, "height": 1512, "fps": 30.0},
            {"id": 1, "name": "Medium", "enabled": True, "width": 1280, "height": 720, "fps": 30.0},
            {"id": 2, "name": "Low", "enabled": True, "width": 640, "height": 360, "fps": 30.0},
        ],
    }


def configure_body(layout=4):
    return {
        "name": "UP Viewport", "nvr": "UNVR4", "streamProtocol": "wss", "streamPort": 7446,
        "liveview": {"name": "View Port", "layout": layout, "slots": [
            {"cameras": [CAM_A], "cycleMode": "time", "cycleInterval": 10},
            {"cameras": [CAM_B], "cycleMode": "time", "cycleInterval": 10},
            {"cameras": [CAM_B, CAM_C], "cycleMode": "motion", "cycleInterval": 10},
            {"cameras": [], "cycleMode": "time", "cycleInterval": 10},
        ]},
        "cameras": [camera(CAM_A, "Front door", mic=True), camera(CAM_B, "Garage"), camera(CAM_C, "Yard")],
    }


def _cert(dirpath: Path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake-protect")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    c, k = dirpath / "c.pem", dirpath / "k.pem"
    c.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    return c, k


class FakeProtect:
    def __init__(self, layout=4):
        self.layout = layout
        self.port = 0
        self.urls: dict[str, str] = {}  # camera id -> RTSP address, for cameras that really play
        self.connections: list[dict] = []  # headers of each main connection
        self.update_connections: list[dict] = []
        self.received: list[ucp4.Message] = []
        self.alias_requests: list[dict] = []
        self.logs: list[str] = []
        self.main_ws = None
        self.updates_ws = None
        self.updates_open = asyncio.Event()
        self.configured = asyncio.Event()
        self._runner = None
        self._tmp = tempfile.TemporaryDirectory()

    async def start(self):
        app = web.Application()
        app.router.add_get("/", self.ws)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*map(str, _cert(Path(self._tmp.name))))
        site = web.TCPSite(self._runner, "127.0.0.1", 0, ssl_context=ctx)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def stop(self):
        await self._runner.cleanup()
        self._tmp.cleanup()

    async def ws(self, request: web.Request):
        ws = web.WebSocketResponse(protocols=("ucp4", "updates"))
        await ws.prepare(request)
        headers = {k.lower(): v for k, v in request.headers.items()}
        if ws.ws_protocol == "updates":
            self.update_connections.append({**headers, "query": dict(request.query)})
            self.updates_ws = ws
            self.updates_open.set()
            async for _ in ws:
                pass
            return ws
        self.connections.append(headers)
        self.main_ws = ws
        asyncio.create_task(self._drive(ws))
        async for msg in ws:
            if msg.type != WSMsgType.BINARY:
                continue
            for m in ucp4.decode_all(msg.data):
                self.received.append(m)
                if m.type == "request" and m.action == "getConsoleInfo":
                    await ws.send_bytes(ucp4.response(m.id, {"consoleId": "53540ea4-b520-512c-af90-ef08f10eb2aa",
                                                             "consoleName": "UNVR"}))
                elif m.type == "request" and m.action == "getStreamAlias":
                    body = m.json_body()
                    self.alias_requests.append(body)
                    alias = f"{body['camera'][-4:]}c{body['channel']}"
                    await ws.send_bytes(ucp4.response(m.id, {
                        "alias": alias, "url": f"wss://127.0.0.1:7446/{alias}?type=ubv",
                        "rtspUrl": self.urls.get(body["camera"], f"rtsp://127.0.0.1:7447/{alias}")}))
                elif m.type == "log":
                    self.logs.append(m.body)
        return ws

    async def _call(self, ws, action, body):
        _, frame = ucp4.request(action, body)
        await ws.send_bytes(frame)

    async def _drive(self, ws):
        await self._call(ws, "getInfo", {})
        await self._call(ws, "networkStatus", {})
        await self._call(ws, "changeUserPassword", {"username": "ui", "passwordOld": "ui", "passwordNew": "s3cret-pass"})
        await self._call(ws, "configure", configure_body(self.layout))
        await self._call(ws, "enableUpdatesChannel", {"uri": f"wss://127.0.0.1:{self.port}",
                                                     "lastUpdateId": "53704449-963a-4ab6-afc8-a7a88b3946db"})
        self.configured.set()

    async def push_motion(self, cam_id, when):
        frame = ucp4.encode({"action": "update", "newUpdateId": "u-2", "modelKey": "camera", "id": cam_id,
                             "modifiedKeys": ["lastMotion"]}, {"lastMotion": when})
        await self.updates_ws.send_bytes(frame)
