"""Command line: vviewport run | status | probe | forget-pin | reset."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import socket
import ssl
import sys
import time
import urllib.request

from . import __version__
from .config import load
from .discovery import PORT, QUERY, parse_tlvs
from .state import State

NAMES = {0x01: "mac", 0x02: "mac_ip", 0x03: "firmware", 0x0A: "uptime", 0x0B: "hostname", 0x0C: "platform",
         0x0F: "signal", 0x10: "sysid", 0x17: "is_default", 0x20: "anonymous_id", 0x26: "controller_id",
         0x2B: "guid", 0x2C: "default_creds"}


def cmd_run(args) -> int:
    from .app import App

    cfg = load(args.config)
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if cfg.display.backend == "window":
        from .macwindow import MacWindow

        return MacWindow(cfg).run()
    if cfg.display.backend == "kms":
        from .piscreen import PiScreen

        return PiScreen(cfg).run()
    return asyncio.run(App(cfg).run())


def cmd_status(args) -> int:
    cfg = load(args.config)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # our own self-signed certificate, on this machine
    try:
        with urllib.request.urlopen(f"https://127.0.0.1:{cfg.device.mgmt_port}/api/v2/status",
                                    context=ctx, timeout=5) as resp:
            print(json.dumps(json.load(resp), indent=2))
            return 0
    except OSError as exc:
        print(f"Service not answering ({exc}). Stored state:")
        st = State(cfg.state_path)
        safe = {k: v for k, v in st.data.items() if k not in ("token", "credential", "configure")}
        print(json.dumps(safe, indent=2))
        return 1


def cmd_probe(args) -> int:
    """Send the discovery query Protect sends and print every answer."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.5)
    sock.sendto(QUERY, (args.host, args.port))
    end = time.monotonic() + args.wait
    seen = 0
    while time.monotonic() < end:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        try:
            tlvs = parse_tlvs(data)
        except (ValueError, Exception):
            continue
        seen += 1
        print(f"\n{addr[0]}:")
        for kind, val in tlvs:
            name = NAMES.get(kind, f"0x{kind:02x}")
            text = val.decode(errors="replace") if kind in (0x03, 0x0B, 0x0C, 0x20) else val.hex()
            print(f"  {name:14} {text}")
    print(f"\n{seen} device(s) answered")
    return 0 if seen else 1


def cmd_forget_pin(args) -> int:
    st = State(load(args.config).state_path)
    st.data.pop("controllerPin", None)
    st.save()
    print("Forgot the pinned Protect certificate. Restart the service.")
    return 0


def cmd_reset(args) -> int:
    st = State(load(args.config).state_path)
    st.factory_reset()
    print("Adoption, password and certificate removed. Restart the service, then remove the old Viewport "
          "from Protect and adopt again.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="vviewport", description="Virtual UniFi Protect Viewport")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-c", "--config", default="/etc/vviewport/config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the virtual Viewport").set_defaults(fn=cmd_run)
    sub.add_parser("status", help="show what the running service is doing").set_defaults(fn=cmd_status)
    p = sub.add_parser("probe", help="send a discovery query and list the answers")
    p.add_argument("--host", default="255.255.255.255")
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--wait", type=float, default=3.0)
    p.set_defaults(fn=cmd_probe)
    sub.add_parser("forget-pin", help="trust a new Protect certificate on next connect").set_defaults(fn=cmd_forget_pin)
    sub.add_parser("reset", help="forget the adoption (stop the service first)").set_defaults(fn=cmd_reset)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
