"""Only the Mac signing key can authorize a replacement for the bundled /ops UI."""

import base64
import os
import stat
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

BUNDLE = Path(__file__).with_name("operations.html")
OVERRIDE = Path("/config/guestpilot-dashboard.gp")
PREFIX = b"GuestPilot /ops v1\n"
MAX_HTML = 512 * 1024


def validate_html(raw):
    html = raw.decode("utf-8")
    if len(raw) > MAX_HTML or not all(marker in html for marker in (
        '<script nonce="__NONCE__">', '<style nonce="__NONCE__">', 'id="login"',
        'id="dashboard"', 'id="generated-reply"', '</script>', '</html>',
    )):
        raise ValueError("Invalid GuestPilot dashboard template")
    return html


def dashboard_html(bundled=False):
    key = os.getenv("GUESTPILOT_DASHBOARD_PUBLIC_KEY")
    if key and not bundled:
        try:
            verifier = Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True))
            fd = os.open(OVERRIDE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_HTML + 64:
                    raise ValueError("Unexpected dashboard file")
                signature, raw = stream.read(64), stream.read(MAX_HTML + 1)
            verifier.verify(signature, PREFIX + raw)
            return validate_html(raw), "signed"
        except (OSError, ValueError, InvalidSignature):
            pass
    return BUNDLE.read_text(encoding="utf-8"), "bundled"
