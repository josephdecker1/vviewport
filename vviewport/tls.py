"""Device certificate and TLS contexts.

The real Viewport makes one self-signed RSA-2048 certificate (CN=UI RSA, O=UI, valid now-5y to
now+20y) on factory reset. It serves it on port 8080 and also presents it as its client
certificate when it connects to Protect on 7442. It pins Protect's certificate on first use
(spec/ucp4.md, "TLS").
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import logging
import os
import ssl
from pathlib import Path
from typing import Any, Optional

LOG = logging.getLogger(__name__)


def ensure_certificate(state_dir: Path, ip: str) -> tuple[Path, Path]:
    cert_path = Path(state_dir) / "device.crt"
    key_path = Path(state_dir) / "device.key"
    if cert_path.is_file() and key_path.is_file():
        return cert_path, key_path
    # Only here, because it takes 4 MB of memory and this runs once in the life of the device.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "UI RSA"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "UI"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=5 * 365))
        .not_valid_after(now + datetime.timedelta(days=20 * 365))
    )
    try:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), critical=False
        )
    except ValueError:
        pass
    cert = builder.sign(key, hashes.SHA256())
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    LOG.info("Made a new device certificate in %s", cert_path)
    return cert_path, key_path


def server_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


def client_context(cert: Path, key: Path) -> ssl.SSLContext:
    """Client context with our certificate. Protect's self-signed cert is checked by pin instead."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


def sha256_hex(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def peer_der(ws: Any) -> Optional[bytes]:
    """Get the server certificate from an aiohttp WebSocket response."""
    ssl_obj = None
    getter = getattr(ws, "get_extra_info", None)
    if getter is not None:
        ssl_obj = getter("ssl_object")
    if ssl_obj is None:
        conn = getattr(getattr(ws, "_response", None), "connection", None)
        transport = getattr(conn, "transport", None)
        if transport is not None:
            ssl_obj = transport.get_extra_info("ssl_object")
    if ssl_obj is None:
        return None
    return ssl_obj.getpeercert(binary_form=True)


def check_pin(stored: Optional[str], der: Optional[bytes]) -> tuple[bool, Optional[str]]:
    """Trust on first use. Returns (ok, pin_to_store)."""
    if der is None:
        return False, None
    actual = sha256_hex(der)
    if not stored:
        return True, actual
    return hmac.compare_digest(stored, actual), None
