"""UCP4 framing: the binary WebSocket message format Protect uses with the Viewport.

Each WebSocket binary frame holds one message: a header part and a body part. Each part has an
8-byte prefix:

    type(1)  1 = header, 2 = body
    format(1) 1 = JSON, 2 = string, 3 = binary
    compressed(1) 0 or 1 (zlib)
    reserved(1) always 0
    length(4) big-endian

Sources: the Viewport capture spec in Silvenga/unifi-viewport-sdk (spec/ucp4.md) and the AI Key
codec in seeARMS/keystone (src/keystone/ucp4.py, Apache-2.0). Written fresh here.
"""

from __future__ import annotations

import json
import struct
import time
import uuid
import zlib
from dataclasses import dataclass
from typing import Any, Optional, Union

PART = struct.Struct(">BBBBI")
HEADER, BODY = 1, 2
FMT_JSON, FMT_STRING, FMT_BINARY = 1, 2, 3
MAX_PART = 16 * 1024 * 1024  # configure bodies of ~260 KB were seen; leave a lot of room

BodyT = Union[dict, str, bytes]


class UCP4Error(ValueError):
    pass


@dataclass
class Message:
    header: dict
    body: BodyT

    @property
    def type(self) -> str:
        return str(self.header.get("type") or "")

    @property
    def action(self) -> str:
        return str(self.header.get("action") or "")

    @property
    def id(self) -> str:
        return str(self.header.get("id") or "")

    def json_body(self) -> dict:
        if isinstance(self.body, dict):
            return self.body
        return {}


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id() -> str:
    return str(uuid.uuid4())


def _part(kind: int, fmt: int, raw: bytes, compress: bool) -> bytes:
    flag = 0
    if compress:
        raw = zlib.compress(raw)
        flag = 1
    if len(raw) > MAX_PART:
        raise UCP4Error("part too large")
    return PART.pack(kind, fmt, flag, 0, len(raw)) + raw


def encode(header: dict, body: BodyT, *, compress: bool = False) -> bytes:
    hraw = json.dumps(header, separators=(",", ":")).encode()
    if isinstance(body, dict):
        fmt, braw = FMT_JSON, json.dumps(body, separators=(",", ":")).encode()
    elif isinstance(body, str):
        fmt, braw = FMT_STRING, body.encode()
    elif isinstance(body, (bytes, bytearray)):
        fmt, braw = FMT_BINARY, bytes(body)
    else:
        raise UCP4Error(f"unsupported body type {type(body)!r}")
    return _part(HEADER, FMT_JSON, hraw, compress) + _part(BODY, fmt, braw, compress)


def _read_part(data: bytes, off: int, want: int) -> tuple[int, Any]:
    if off + PART.size > len(data):
        raise UCP4Error("truncated part prefix")
    kind, fmt, flag, _res, length = PART.unpack_from(data, off)
    off += PART.size
    if kind != want:
        raise UCP4Error(f"expected part type {want}, got {kind}")
    if length > MAX_PART or off + length > len(data):
        raise UCP4Error("truncated or oversized part")
    raw = data[off : off + length]
    off += length
    if flag == 1:
        d = zlib.decompressobj()
        raw = d.decompress(raw, MAX_PART + 1)
        if len(raw) > MAX_PART or d.unconsumed_tail:
            raise UCP4Error("decompressed part too large")
    elif flag != 0:
        raise UCP4Error(f"unknown compression flag {flag}")
    if fmt == FMT_JSON:
        try:
            val: Any = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise UCP4Error(f"bad JSON: {exc}") from exc
    elif fmt == FMT_STRING:
        val = raw.decode("utf-8", errors="replace")
    elif fmt == FMT_BINARY:
        val = bytes(raw)
    else:
        raise UCP4Error(f"unknown part format {fmt}")
    return off, val


def decode(data: bytes) -> Message:
    """Decode one message. Extra bytes after it are rejected."""
    msgs = decode_all(data)
    if len(msgs) != 1:
        raise UCP4Error(f"expected 1 message, found {len(msgs)}")
    return msgs[0]


def decode_all(data: bytes) -> list[Message]:
    """Decode every message in a frame (the spec allows more than one per frame)."""
    data = bytes(data)
    out: list[Message] = []
    off = 0
    while off < len(data):
        off, header = _read_part(data, off, HEADER)
        if not isinstance(header, dict):
            raise UCP4Error("header part is not a JSON object")
        off, body = _read_part(data, off, BODY)
        out.append(Message(header=header, body=body))
    if not out:
        raise UCP4Error("empty frame")
    return out


def request(action: str, body: Optional[dict] = None, *, req_id: Optional[str] = None) -> tuple[str, bytes]:
    rid = req_id or new_id()
    header = {"type": "request", "id": rid, "timestamp": now_ms(), "action": action}
    return rid, encode(header, body if body is not None else {})


def response(req_id: str, body: Optional[dict] = None, *, error: str = "", error_code: int = 0) -> bytes:
    header = {"type": "response", "id": req_id, "timestamp": now_ms(), "error": error, "errorCode": error_code}
    return encode(header, body if body is not None else {})


def log(text: str, level: str = "info") -> bytes:
    header = {"id": new_id(), "timestamp": now_ms(), "type": "log", "level": level}
    return encode(header, text)
