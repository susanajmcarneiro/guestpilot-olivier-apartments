"""Configure and start the GuestPilot Home Assistant add-on."""

import json
import logging
import os
from pathlib import Path

import uvicorn

DATA = Path("/data")
CONFIG = Path("/config")


def configure(data=DATA, config=CONFIG):
    os.umask(0o077)
    options_file = data / "options.json"
    options = json.loads(options_file.read_text()) if options_file.exists() else {}
    codex_home = config / "codex"
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    codex_home.chmod(0o700)
    for path in (codex_home / "auth.json", config / "google-service-account.json"):
        if path.is_file():
            path.chmod(0o600)

    callback_url = options.get("pms_callback_url")
    callback_token = options.get("pms_callback_token")
    if any(value is not None and (not isinstance(value, str) or "\x00" in value)
           for value in (callback_url, callback_token)):
        logging.getLogger(__name__).warning(
            "PMS callback delivery disabled because the callback options are invalid. Polling remains available."
        )
        callback_url = callback_token = None

    os.environ.update({
        "CODEX_HOME": str(codex_home),
        "PMS_INBOX_DB": str(data / "pms_inbox.sqlite3"),
        "PMS_INFO_DB": str(data / "apartment_info.sqlite3"),
        "PMS_GUIDES_DB": str(data / "apartment_guides.sqlite3"),
        "GUESTPILOT_DASHBOARD_TOKEN": options.get("dashboard_token") or "",
        "GUESTPILOT_DASHBOARD_PUBLIC_KEY": options.get("dashboard_public_key") or "",
        "APP_TOKEN": options.get("app_token") or "",
        "PMS_CALLBACK_URL": callback_url or "",
        "PMS_CALLBACK_TOKEN": callback_token or "",
    })
    if "reply_body_limit_mib" in options:
        os.environ["GUESTPILOT_REPLY_BODY_MIB"] = str(options["reply_body_limit_mib"])
    for name, option in {
        "PMS_OLLAMA_URL": "ollama_url",
        "APARTMENT_VISION_MODEL": "vision_model",
        "PMS_SYNC_INTERVAL_SECONDS": "sync_interval_seconds",
    }.items():
        if options.get(option):
            os.environ[name] = str(options[option])

    if options.get("sync_google_sheet"):
        credentials = config / "google-service-account.json"
        sheet_id = options.get("google_sheet_id")
        if not sheet_id or not credentials.is_file():
            raise SystemExit("Google sync requires google_sheet_id and /config/google-service-account.json.")
        os.environ["PMS_GOOGLE_SHEET_ID"] = sheet_id
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(credentials)


def main():
    configure()

    from app.pms_api import app

    uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)


if __name__ == "__main__":
    main()
