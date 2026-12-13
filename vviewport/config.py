"""Settings, read from a TOML file (default /etc/vviewport/config.toml)."""

from __future__ import annotations

import ipaddress
import os
import socket
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

# Identity a real UP Viewport reports (firmware 1.4.33). From captures in
# Silvenga/unifi-viewport-sdk spec/viewport-summary.md.
VIEWPORT_TYPE = "UP Viewport"
VIEWPORT_SYSID = 0xE980
VIEWPORT_FW = "1.4.33"
VIEWPORT_FW_STRING = "UPV.qcs605.v1.4.33.0.4698daf26.260416.1114"
VIEWPORT_GUID = "1385fe74-06ad-496f-933e-c1785e3d7947"


@dataclass
class DeviceConfig:
    # Network interface whose IP and MAC the device advertises. Empty means the default route's interface.
    interface: str = ""
    # Override the advertised IP or MAC. Empty means read them from the interface.
    ip: str = ""
    mac: str = ""
    hostname: str = VIEWPORT_TYPE
    model: str = VIEWPORT_TYPE
    sysid: int = VIEWPORT_SYSID
    firmware_version: str = VIEWPORT_FW
    firmware_string: str = VIEWPORT_FW_STRING
    guid: str = VIEWPORT_GUID
    mgmt_port: int = 8080  # hardcoded on the real device; Protect connects here
    discovery_port: int = 10001


@dataclass
class ControllerConfig:
    # Optional. If set, only this host (and allowed_peers) may adopt the device over /api/adopt.
    host: str = ""
    allowed_peers: list = field(default_factory=list)
    # Optional cross-VLAN help, copied from Keystone's idea: send unsolicited discovery packets to
    # Protect's UDP discovery socket. 0 turns it off. See docs/status.md.
    announce_port: int = 0


@dataclass
class DisplayConfig:
    # "kms" (the whole screen of a Raspberry Pi, without a desktop), "window" (one macOS window for all tiles),
    # "mpv" (one mpv window per tile on an X server) or "log" (prints what it would play).
    backend: str = "mpv"
    # Screen size in pixels. 0 means ask xrandr/xdpyinfo, then fall back to 1920x1080. "kms" always asks the screen.
    width: int = 0
    height: int = 0
    # Which Protect stream to ask for: "auto" (by tile size and decode budget), "high", "medium" or "low".
    quality: str = "auto"
    # Decode budget in pixels per second across all tiles. Pi 3 hardware H.264 is about 1080p30.
    # 0 means no limit. Tiles over budget drop to a lower channel, then go blank.
    decode_budget: int = 1920 * 1080 * 30
    # Largest stream (width x height) the decoder can take. Pi 3 hardware H.264 stops at 1920x1088.
    # 0 means no limit (Pi 5, x86).
    max_stream_pixels: int = 1920 * 1088
    # What the display chip can show: tiles, and pixels in one line of all camera pictures together. 0 means no limit.
    # "kms" sets both.
    max_tiles: int = 0
    max_line: int = 0
    # Bytes a second that the display chip may read for the camera pictures, and the refresh of the screen it counts with.
    # 0 means no limit. "kms" sets both.
    max_membus: int = 0
    refresh: int = 60
    # With quality "auto" on kms, give a tile a larger stream than it needs while every limit above holds: it looks
    # sharper, because the small streams of UniFi cameras carry little data. false turns it off.
    sharpen: bool = True
    # What to do with H.265 cameras: "software" (CPU decode, slow on a Pi 3), "skip" (leave blank),
    # or "hardware" (Pi 4/5 and most x86 boxes).
    h265: str = "software"
    show_names: bool = True
    # mpv extra arguments, for example ["--hwdec=v4l2m2m-copy"].
    mpv_path: str = "mpv"
    mpv_args: list = field(default_factory=list)
    hwdec: str = "auto-copy"
    gap: int = 2  # pixels between tiles
    # Use rtsps:// (port 7441) instead of rtsp:// (7447) when building URLs in api mode.
    rtsps: bool = False


@dataclass
class ApiSourceConfig:
    """Fallback mode: read a live view from the Protect API instead of being adopted."""

    host: str = ""
    username: str = ""
    password_file: str = ""  # file holding the password, so it is not in the config
    liveview: str = ""  # live view name; empty means the user's default
    poll_seconds: int = 60
    verify_tls: bool = False


@dataclass
class Config:
    # "adopt" = act as a Viewport that Protect adopts. "api" = fallback that reads a live view with a local user.
    mode: str = "adopt"
    state_dir: str = "/var/lib/vviewport"
    log_level: str = "INFO"
    device: DeviceConfig = field(default_factory=DeviceConfig)
    controller: ControllerConfig = field(default_factory=ControllerConfig)
    display: DisplayConfig = field(default_factory=DisplayConfig)
    api: ApiSourceConfig = field(default_factory=ApiSourceConfig)

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir)


def _fill(obj: Any, data: dict, where: str) -> None:
    known = {f.name: f for f in fields(obj)}
    for key, val in data.items():
        if key not in known:
            raise ValueError(f"unknown setting {where}{key}")
        cur = getattr(obj, key)
        if is_dataclass(cur):
            if not isinstance(val, dict):
                raise ValueError(f"{where}{key} must be a table")
            _fill(cur, val, f"{where}{key}.")
        else:
            setattr(obj, key, val)


def load(path: str | os.PathLike | None) -> Config:
    cfg = Config()
    if path and Path(path).is_file():
        with open(path, "rb") as fh:
            _fill(cfg, tomllib.load(fh), "")
    if isinstance(cfg.device.sysid, str):
        cfg.device.sysid = int(cfg.device.sysid, 16)
    if cfg.mode not in ("adopt", "api"):
        raise ValueError("mode must be 'adopt' or 'api'")
    return cfg


# ---------------------------------------------------------------- network helpers


def default_interface() -> str:
    try:
        with open("/proc/net/route") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    return "eth0"


def interface_mac(iface: str) -> str:
    try:
        raw = Path(f"/sys/class/net/{iface}/address").read_text().strip()
        return raw.replace(":", "").upper()
    except OSError:
        return ""


def interface_ip(iface: str) -> str:
    """Best effort: the source IP the kernel would use for the default route."""
    try:
        import fcntl

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        packed = fcntl.ioctl(s.fileno(), 0x8915, iface[:15].encode().ljust(256, b"\0"))  # SIOCGIFADDR
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def link_speed_mbps(iface: str) -> int:
    try:
        val = int(Path(f"/sys/class/net/{iface}/speed").read_text().strip())
        return val if val > 0 else 100
    except (OSError, ValueError):
        return 100


def normalize_mac(mac: str) -> str:
    clean = mac.replace(":", "").replace("-", "").strip().upper()
    if len(clean) != 12 or any(c not in "0123456789ABCDEF" for c in clean):
        raise ValueError(f"bad MAC {mac!r}")
    return clean


def is_private_ipv4(ip: str) -> bool:
    """The real Viewport answers discovery only from these ranges (spec/discovery.md)."""
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    nets = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "1.2.3.0/24")
    return any(addr in ipaddress.IPv4Network(n) for n in nets)
