"""Bounded, allowlisted diagnostics for authenticated Chatbot_CreateReply failures."""

import base64
import json
import os
import re
from io import BytesIO

from PIL import Image, ImageOps

MAX_MESSAGES = 1000
MAX_SNAPSHOT = 512 * 1024
MAX_STORAGE = 32 * 1024 * 1024
MAX_PREVIEWS = 4
MASK = "[oculto]"
# Treat the rest of a credential-bearing line as secret, including quoted values.
CREDENTIAL = re.compile(
    r"(?i)\b(?:authorization|bearer|basic\s+[a-z0-9+/]{8,}|(?:access|refresh|api|app|auth|callback|dashboard)?[ _-]?"
    r"token|api[ _-]?key|password|passwd|passcode|secret|senha|palavra.passe|contraseña|"
    r"wi.?fi[ _-]?(?:code|key|password)|pin|access code|door code|código de acesso)\b[^\n]*"
)
LINK = re.compile(r"""(?i)(?:https?://|//|data:|www\.)[^\s<>"']+|(?<!\S)[^\s<>"'?]*\?[^\s<>"'=]*=[^\s<>"']*""")
OPAQUE = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+|\b(?:sk-|ghp_)[\w-]{8,}|[A-Za-z0-9_+/=-]{64,}")
TAG = re.compile(r"<[^>]{0,2048}>")
CONTACT = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+|(?<!\w)\+?\d(?:[ ()-]?\d){8,14}(?!\w)")


def redact(value, *, contact=False):
    for key in ("APP_TOKEN", "PMS_CALLBACK_TOKEN", "GUESTPILOT_DASHBOARD_TOKEN"):
        secret = os.getenv(key)
        if secret:
            value = value.replace(secret, MASK)
    if "-----BEGIN " in value and "PRIVATE KEY" in value:
        return MASK
    value = LINK.sub("[ligação oculta]", value)
    value = CREDENTIAL.sub(MASK, value)
    value = OPAQUE.sub(MASK, value)
    if contact:
        value = CONTACT.sub(MASK, value)
    return value.encode("utf-8", "replace").decode()


def project(messages):
    """Keep the original slots, independent of subsequent model coercion/sorting."""
    if not isinstance(messages, list):
        return None
    count = len(messages)
    indices = range(count) if count <= MAX_MESSAGES else [*range(MAX_MESSAGES - 1), count - 1]
    items = []
    remaining = MAX_PREVIEWS
    for i in indices:
        source = messages[i]
        if not isinstance(source, dict):
            items.append((i, None, 0, []))
            continue
        fields = {k: source[k] for k in ("message_id", "sender", "sent_at", "text") if k in source}
        photos = source.get("photos_base64")
        photos = photos if isinstance(photos, list) else []
        legacy = [source["photo_base64"]] if source.get("photo_base64") is not None else []
        candidates = [s for s in (legacy + photos[:remaining])[:remaining]
                      if isinstance(s, str) and 0 < len(s) <= 512 * 1024]
        remaining -= len(candidates)
        items.append((i, fields, len(photos) + len(legacy), candidates))
    return count, items


def thumbnail(encoded):
    """Decode only small raster images. Re-encode pixels without EXIF or other metadata."""
    try:
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as img:
            if img.width * img.height > 2_000_000 or max(img.size) > 4096:
                return None
            img.thumbnail((160, 160))
            pixels = ImageOps.exif_transpose(img).convert("RGB")
            pixels.info.clear()
            out = BytesIO()
            pixels.save(out, format="JPEG", quality=65)
            return base64.b64encode(out.getvalue()).decode("ascii")
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None


def snapshot(projected):
    if projected is None:
        return None
    count, items = projected
    messages = []
    remaining = MAX_SNAPSHOT - 1024
    scan_budget = MAX_SNAPSHOT
    # Reserve space for the actual last item even when an earlier message is huge.
    for index, fields, photos, candidates in reversed(items):
        row = {"index": index, "photo_count": photos}
        if fields is None:
            row["invalid"] = True
        else:
            for name, value in fields.items():
                if isinstance(value, str):
                    limit = min(scan_budget, remaining, 65536 if name == "text" else 512)
                    if len(value) > limit:
                        row["truncated"] = True
                        value = value[:limit]
                    scan_budget -= len(value)
                    value = redact(value, contact=name == "text")
                    if name == "text" and re.search(r"(?i)<(?:a|img)\b", value):
                        value = TAG.sub("[anexo]", value)
                elif value is not None and not isinstance(value, (int, float, bool)):
                    value = "[formato inválido]"
                row[name] = value
            if candidates:
                row["previews"] = []
                for candidate in candidates:
                    try:
                        image = thumbnail(candidate)
                    except Exception:
                        # A faulty image decoder must not discard the entire submitted thread.
                        continue
                    if image:
                        row["previews"].append(image)
        size = len(json.dumps(row, ensure_ascii=False).encode()) + 2
        if size > remaining:
            if messages:
                break
            row = {"index": index, "truncated": True, "photo_count": photos}
            size = len(json.dumps(row)) + 2
        remaining -= size
        messages.append(row)
        if remaining < 256 or scan_budget <= 0:
            break
    return json.dumps({"count": count, "messages": list(reversed(messages))},
                      ensure_ascii=False).encode()
