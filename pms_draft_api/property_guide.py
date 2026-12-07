"""Read the public offers page for the current apartment when the guest needs it."""
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

INBOX_DB = Path(__file__).with_name("pms_inbox.sqlite3")


def official(url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc == "olivier.outsystemscloud.com"
            and parts.path == "/PropertyGuide/PageContent")


def read_offers(url):
    if not official(url):
        return ""
    from playwright.sync_api import Error, sync_playwright

    with closing(sqlite3.connect(os.getenv("PMS_INBOX_DB") or INBOX_DB, timeout=10)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS offers(url TEXT PRIMARY KEY, updated REAL, body TEXT)")
        row = db.execute("SELECT updated,body FROM offers WHERE url=?", (url,)).fetchone()
        if row and time.time() - row[0] < 86400:
            return row[1]
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.getenv("PMS_CHROMIUM") or None)
                page = browser.new_page()
                response = page.goto(url, wait_until="networkidle", timeout=25000)
                if not response or not response.ok or not official(page.url):
                    return ""
                root = page.locator("#reactContainer")
                page.wait_for_function(
                    "() => (document.querySelector('#reactContainer')?.innerText.trim().length || 0) > 80",
                    timeout=10000)
                body = root.inner_text().strip()
        except Error:
            return ""
        with db:
            db.execute("INSERT OR REPLACE INTO offers VALUES(?,?,?)", (url, time.time(), body))
        return body
