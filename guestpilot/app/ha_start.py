"""The script Docker runs when Home Assistant starts GuestPilot. It reads the Home Assistant settings, tells GuestPilot where to find its databases and credentials, and starts the existing API on port 8000. It also adds a /health endpoint so Home Assistant can check whether the service is running."""

import json
import os
from pathlib import Path

import uvicorn
from fastapi.routing import APIRoute

DATA = Path("/data")
CONFIG = Path("/config")


def configure(data=DATA, config=CONFIG):
    options_file = data / "options.json"
    options = json.loads(options_file.read_text()) if options_file.exists() else {}
    codex_home = config / "codex"
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)

    os.environ.update({
        "CODEX_HOME": str(codex_home),
        "PMS_INBOX_DB": str(data / "pms_inbox.sqlite3"),
        "PMS_INFO_DB": str(data / "apartment_info.sqlite3"),
        "PMS_GUIDES_DB": str(data / "apartment_guides.sqlite3"),
        "PMS_DATA_FILE": str(config / "database.json"),
        "PMS_LOCAL_DIRECTORY": str(config / "local_directory.json"),
        "APP_TOKEN": options.get("app_token") or "",
    })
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

    from app.create_draft import app as draft_app
    from app.integration_api import app

    for route in draft_app.router.routes:
        if isinstance(route, APIRoute):
            app.router.routes.append(route)

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)


if __name__ == "__main__":
    main()
