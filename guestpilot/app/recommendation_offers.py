"""Read the public property guide for the current apartment when the guest needs it."""
from contextlib import contextmanager
import os
import re
import time
from urllib.parse import parse_qs, urlsplit

from apartment_spreadsheet import check_url
from app.pms_database import database


def official(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc == "olivier.outsystemscloud.com"
            and parts.path == "/PropertyGuide/PageContent")


def check_browser_request(route):
    try:
        check_url(route.request.url)
    except (OSError, ValueError):
        route.abort()
    else:
        route.continue_()


def guide_property(url):
    if not isinstance(url, str) or not official(url):
        return None
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("p", [])
    if len(values) == 1 and values[0].strip():
        return values[0]
    return None


@contextmanager
def guide_browser(url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        check_url(url)
        browser = pw.chromium.launch(executable_path=os.getenv("PMS_CHROMIUM") or None,
                                     args=["--no-proxy-server"])
        context = browser.new_context(service_workers="block")
        context.route("**/*", check_browser_request)
        yield context.new_page()


def load_page(page, url, *, stay=False):
    response = page.goto(url, wait_until="networkidle", timeout=25000)
    if not response or not response.ok or not official(page.url):
        return None
    page.wait_for_function(
        """stay => {
            const text = document.querySelector('#reactContainer')?.innerText.trim() || '';
            return text.length > 80 || (stay && /arrival instructions|departure instructions/i.test(text));
        }""", arg=stay, timeout=10000)
    return page.locator("#reactContainer")


GUIDE_TOPICS = {
    "arrival": r"arrival(?: instructions)?|check[ -]?in(?: instructions)?|chegada|instruções de chegada",
    "departure": r"departure(?: instructions)?|check[ -]?out(?: instructions)?|saída|instruções de saída",
}


def open_instructions(page, root, section):
    """Discover the section in the supplied guide, without guessing menu numbers."""
    pattern = re.compile(rf"^\s*(?:{GUIDE_TOPICS[section]})\s*$", re.I)
    heading = root.get_by_text(pattern).first
    # Some layouts put the section links inside a collapsed navigation menu.
    if not heading.is_visible():
        menu = root.get_by_role("button", name=re.compile(r"^(?:(?:open|abrir) )?menu$", re.I)).first
        if menu.is_visible() and menu.get_attribute("aria-expanded") != "true":
            menu.click(timeout=3000)
            heading.wait_for(state="visible", timeout=4000)
    if not heading.is_visible():
        return root
    href = heading.evaluate("el => el.closest('a[href]')?.href || null")
    if href and href != page.url:
        if guide_property(href) != guide_property(page.url):
            return None
        return load_page(page, href, stay=True)
    clickable = heading.evaluate("""element => {
        const control = element.closest('button,summary,[role=tab],[role=button],[aria-expanded]') || element;
        if (control.matches('[aria-expanded=true],[aria-selected=true],details[open] > summary')) return false;
        return control.matches('button,summary,[role=tab],[role=button],[aria-expanded=false]') ||
               getComputedStyle(control).cursor === 'pointer';
    }""")
    if clickable:
        previous = root.inner_text()
        heading.click(timeout=3000)
        page.wait_for_function(
            "before => document.querySelector('#reactContainer')?.innerText !== before",
            arg=previous, timeout=5000)
        page.wait_for_load_state("networkidle", timeout=10000)
    return root


def read_stay_section(url, section):
    """Read fresh guest-facing policy text and link targets, never the offers cache."""
    from playwright.sync_api import Error

    key = guide_property(url)
    if not key:
        return None
    try:
        with guide_browser(url) as page:
            root = load_page(page, url, stay=True)
            if root is None or guide_property(page.url) != key:
                return None
            root = open_instructions(page, root, section)
            if root is None or guide_property(page.url) != key:
                return None
            text = root.inner_text().strip()
            if not re.search(GUIDE_TOPICS[section], text, re.I):
                return None
            # innerText alone loses partner URLs behind buttons. Keep only public HTTPS links.
            links = root.locator("a[href]").evaluate_all("""anchors => anchors
                .filter(a => a.getClientRects().length && a.protocol === 'https:' &&
                    !a.username && !a.password && !a.search && !a.hash && a.href.length <= 512)
                .slice(0, 30).map(a => ({label: a.innerText.trim().slice(0, 120), url: a.href}))""")
            return {"text": text[:60000], "links": links, "url": page.url} if text else None
    except (Error, OSError, ValueError):
        return None


def read_offers(url):
    if not official(url):
        return ""
    from playwright.sync_api import Error

    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS offers(url TEXT PRIMARY KEY, updated REAL, body TEXT)")
        row = db.execute("SELECT updated,body FROM offers WHERE url=?", (url,)).fetchone()
        if row and time.time() - row[0] < 86400:
            return row[1]
        try:
            with guide_browser(url) as page:
                root = load_page(page, url)
                if root is None:
                    return ""
                body = root.inner_text().strip()
        except (Error, OSError, ValueError):
            return ""
        db.execute("INSERT OR REPLACE INTO offers VALUES (?, ?, ?)", (url, time.time(), body))
        return body
