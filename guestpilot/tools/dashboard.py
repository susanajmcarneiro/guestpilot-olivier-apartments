"""Prepare and install a signed dashboard from the Mac. No service credentials required."""

import argparse
import base64
import os
from pathlib import Path
import sys
import tempfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.dashboard_assets import BUNDLE, OVERRIDE, PREFIX, validate_html

KEY = Path.home() / ".guestpilot" / "dashboard.ed25519"


def signing_key(create=False):
    if create and not KEY.exists():
        KEY.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(KEY, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(Ed25519PrivateKey.generate().private_bytes_raw())
    if KEY.is_symlink() or KEY.stat().st_mode & 0o077:
        raise SystemExit("Expected a private signing key with mode 600.")
    return Ed25519PrivateKey.from_private_bytes(KEY.read_bytes())


def publish(folder, key):
    raw = BUNDLE.read_bytes()
    validate_html(raw)
    signed = key.sign(PREFIX + raw) + raw
    destination = folder / OVERRIDE.name
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(signed)
            file.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    if destination.read_bytes() != signed:
        raise SystemExit("Dashboard verification failed.")
    print(f"Installed {destination}. Reload /ops.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init")
    commands.add_parser("publish").add_argument("folder", type=Path)
    args = parser.parse_args()
    key = signing_key(args.action == "init")
    if args.action == "init":
        print(base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii"))
    else:
        publish(args.folder, key)
