"""Import an Olivier Apartments workbook and index its linked documents locally."""

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import sys
import unicodedata
from contextlib import closing
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, urldefrag
from urllib.error import HTTPError
from ssl import create_default_context
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

DEFAULT_DB = Path(__file__).with_name("apartment_info.sqlite3")
SCHEMA = """
CREATE TABLE IF NOT EXISTS apartments(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS facts(
 id INTEGER PRIMARY KEY, apartment TEXT REFERENCES apartments, sheet TEXT,
 field TEXT, value TEXT, cell TEXT, guest INTEGER, UNIQUE(sheet,cell));
CREATE INDEX IF NOT EXISTS by_apartment ON facts(apartment);
CREATE TABLE IF NOT EXISTS sources(
 url TEXT PRIMARY KEY, digest TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS links(
 fact INTEGER REFERENCES facts ON DELETE CASCADE, url TEXT REFERENCES sources,
 PRIMARY KEY(fact,url));
CREATE TABLE IF NOT EXISTS pending_sync (
 url TEXT PRIMARY KEY REFERENCES sources(url));
CREATE TABLE IF NOT EXISTS drive_sheet_sync (
 id INTEGER PRIMARY KEY CHECK(id=1), modified_time TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_validators (
 url TEXT PRIMARY KEY REFERENCES sources(url), etag TEXT, last_modified TEXT);
CREATE TABLE IF NOT EXISTS pages(
 digest TEXT, page INTEGER, part INTEGER, text TEXT,
 PRIMARY KEY(digest,page,part));
"""

# Guest retrieval uses selected columns. All original values stay in the database.
DETAIL_FIELDS = {"Morada", "Estacionamento", "Wifi speed", "AC Quarto", "AC Sala",
                 "Tipol.", "WC", "Bébé", "Área útil", "Pax", "Espaço exterior",
                 "Barulho", "Tamanho Cama", "Nome cama (Continental Europe)",
                 "Tamanho sofá-cama", "Lixo"}
APPLIANCE_FIELDS = {"Frigorífico", "Loiça (Máquina)", "Roupa (Máquina)",
 "Secar Roupa (Máquina)", "Máquina Café", "Microondas (Forno de)", "Torradeira",
 "Placa gás (G)/Vitrocerâmica (V)/ Indução (I)", "Fogão/Forno", "Chaleira",
 "Esquentador", "Termoacumulador", "Exaustor", "Varinha mágica", "Ferro Engomar",
 "AC/Ventoínha", "Aquecedor", "Televisão", "Wifi (Mbps)", "Leitor DVD",
 "Secador Cabelo", "Aspirador", "Desumidificador", "Alarme CO"}
HOB_FIELD = "Placa gás (G)/Vitrocerâmica (V)/ Indução (I)"

def public_appliance(field):
    heading = field.splitlines()[0]
    return heading in APPLIANCE_FIELDS or heading.startswith(HOB_FIELD + ".")


ALIASES = {"Torradeira":"toaster", "Estacionamento":"parking", "Morada":"address",
           "Lixo":"trash garbage recycling", "Espaço exterior":"balcony terrace",
           "Tamanho Cama":"bed size", "AC/Ventoínha":"air conditioning conditioner"}
URL = re.compile(r"https?://[^\s<>\"\[\]]+", re.I)
ABSENT = {"n/a", "não", "nao", "no"}


def import_workbook(db, filename, queue_changes=False, *, drive_modified_time=None):
    """Replace the workbook snapshot atomically. Keep previously processed guides."""
    from openpyxl import load_workbook
    book = load_workbook(filename, data_only=True)
    try:
        sheets = book.worksheets[:2]
        if [s.title.strip().casefold() for s in sheets] != ["apt details", "eletrodomésticos"]:
            raise ValueError("Expected Apt details and Eletrodomésticos as the first two tabs.")
        with db:
            db.execute("DELETE FROM drive_sheet_sync")
            before = workbook_links(db) if queue_changes else {}
            db.execute("DELETE FROM facts")
            db.execute("DELETE FROM apartments")
            for sheet in sheets:
                header, *rows = sheet.iter_rows()
                if drive_modified_time is not None:
                    if not header[0].value:
                        raise ValueError(f"Missing header in {sheet.title}")
                    for row in (header, *rows):
                        for cell in row:
                            if cell.data_type == "e":
                                raise ValueError(f"Spreadsheet error in {sheet.title} {cell.coordinate}")
                seen = set()
                for row in rows:
                    apt = str(row[0].value or "").strip()
                    if not apt:
                        if any(c.value is not None for c in row[1:]):
                            raise ValueError(f"Missing apartment ID at {sheet.title} {row[0].coordinate}")
                        continue
                    if apt in seen:
                        raise ValueError(f"Duplicate apartment ID in {sheet.title}: {apt}")
                    seen.add(apt)
                    db.execute("INSERT OR IGNORE INTO apartments VALUES (?)", (apt,))
                    for h, c in zip(header[1:], row[1:]):
                        if h.value is None:
                            continue
                        field = str(h.value).strip()
                        value = "" if c.value is None else str(c.value).strip()
                        urls = set()
                        for raw in URL.findall(value):
                            url = raw.rstrip(".,;")
                            while url.endswith(")") and url.count(")") > url.count("("):
                                url = url[:-1]
                            urls.add(url)
                        if c.hyperlink and c.hyperlink.target:
                            urls.add(c.hyperlink.target.strip())
                        guest = field in DETAIL_FIELDS if sheet == sheets[0] else public_appliance(field)
                        cur = db.execute("INSERT INTO facts(apartment,sheet,field,value,cell,guest) VALUES(?,?,?,?,?,?)",
                                         (apt, sheet.title, field, value, c.coordinate, guest))
                        for url in urls:
                            if urlsplit(url).scheme.lower() in {"http", "https"}:
                                url = urldefrag(url).url
                                db.execute("INSERT OR IGNORE INTO sources(url) VALUES(?)", (url,))
                                db.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (cur.lastrowid, url))
                if not seen:
                    raise ValueError(f"No apartment IDs found in {sheet.title}.")
            if queue_changes:
                after = workbook_links(db)
                for key in sorted(before.keys() | after.keys()):
                    old = before.get(key, set())
                    new = after.get(key, set())
                    if old == new:
                        continue
                    sheet, cell, apartment = key
                    print(f"{sheet} {cell} ({apartment})", flush=True)
                    for url in sorted(old - new):
                        print(f"  Removed {url}", flush=True)
                    for url in sorted(new - old):
                        print(f"  Added   {url}", flush=True)
                        db.execute("""INSERT OR IGNORE INTO pending_sync(url)
                                      SELECT url FROM sources
                                      WHERE url=? AND digest IS NULL""", (url,))
                db.execute("""DELETE FROM pending_sync WHERE NOT EXISTS
                              (SELECT 1 FROM links WHERE links.url=pending_sync.url)""")
            if drive_modified_time is not None:
                db.execute("INSERT INTO drive_sheet_sync VALUES (1,?)", (drive_modified_time,))
    finally:
        book.close()


def workbook_links(db):
    result = {}
    for sheet, cell, apartment, url in db.execute("""
        SELECT f.sheet, f.cell, f.apartment, l.url
        FROM facts f JOIN links l ON l.fact=f.id
    """):
        result.setdefault((sheet, cell, apartment), set()).add(url)
    return result


def check_url(url):
    address = urlsplit(url)
    if address.scheme not in {"http", "https"} or not address.hostname or address.username is not None:
        raise ValueError("Expected a public HTTP(S) URL")
    port = address.port if address.port is not None else (443 if address.scheme == "https" else 80)
    addresses = socket.getaddrinfo(address.hostname, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(entry[4][0]).is_global for entry in addresses):
        raise ValueError("Skipped non-public address")


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url):
    body, mime, _, _ = download_if_changed(url, None, None)
    return body, mime


def download_if_changed(url, etag, last_modified):
    check_url(url)
    headers = {"User-Agent": "OlivierApartmentGuideImporter/1.0"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    tls = create_default_context()
    try:
        import certifi
    except ImportError:
        pass
    else:
        tls.load_verify_locations(certifi.where())
    try:
        with build_opener(ProxyHandler({}), PublicRedirect(), HTTPSHandler(context=tls)).open(Request(url, headers=headers), timeout=15) as response:
            body = response.read(64 * 1024**2 + 1)
            if len(body) > 64 * 1024**2:
                raise ValueError("Source exceeds 64 MiB")
            return (body, response.headers.get_content_type(),
                    response.headers.get("ETag"), response.headers.get("Last-Modified"))
    except HTTPError as exc:
        if exc.code != 304 or not (etag or last_modified):
            raise
        exc.close()
        return None, None, etag, last_modified


def describe(image, model):
    prompt = ("Transcribe visible labels and instructions. Describe diagrams, button symbols "
              "and their positions in English. Preserve model numbers. Only describe what "
              "is visible. Mark illegible text as unclear.")
    payload = {"model": model, "prompt": prompt, "stream": False,
               "images": [base64.b64encode(image).decode()], "options": {"temperature": 0}}
    ollama_url = os.getenv("PMS_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    req = Request(f"{ollama_url}/api/generate", data=json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=360) as res:
        result = json.load(res)["response"].strip()
    if not result:
        raise ValueError("Local vision model returned no description")
    return result


def extract(body, mime, model):
    import pymupdf
    from lxml import html
    from PIL import Image, ImageOps

    if body.lstrip().startswith(b"%PDF") or mime == "application/pdf":
        with pymupdf.open(stream=body, filetype="pdf") as doc:
            total = len(doc)

            for page in doc:
                page_number = page.number + 1
                text = page.get_text().strip()

                if len(text) < 120:
                    print(
                        f"    Page {page_number}/{total}: asking Ollama to read the scan...",
                        flush=True,
                    )
                    scale = 1800 / max(page.rect.width, page.rect.height)
                    image = page.get_pixmap(
                        matrix=pymupdf.Matrix(scale, scale),
                        alpha=False,
                    )
                    try:
                        visual_description = describe(image.tobytes("png"), model)
                    except ValueError as exc:
                        print(f"    Page {page_number}/{total}: skipping image description ({exc})", flush=True)
                        visual_description = ""

                    if visual_description:
                        text = f"{text}\n{visual_description}".strip()
                else:
                    print(
                        f"    Page {page_number}/{total}: extracted PDF text",
                        flush=True,
                    )

                yield page_number, text

    elif mime in {"text/html", "application/xhtml+xml"} or b"<html" in body[:4096].lower():
        root = html.fromstring(body)
        for element in root.xpath("//script|//style|//nav|//footer|//noscript|//header"):
            element.drop_tree()
        main = (root.xpath("//main|//article") or [root])[0]
        yield 0, " ".join(main.itertext())

    elif mime.startswith("text/plain"):
        yield 0, body.decode("utf-8-sig")

    else:
        with Image.open(BytesIO(body)) as original:
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((2200, 2200))
            out = BytesIO()
            image.save(out, "PNG")
            yield 1, describe(out.getvalue(), model)


def fetch_sources(db, model, refresh=False, limit=None, changed_only=False, *, revalidate=None):
    condition = "" if refresh else "AND s.digest IS NULL"
    if changed_only:
        condition = "AND s.url IN (SELECT url FROM pending_sync)"
    urls = db.execute(f"""SELECT DISTINCT s.url,s.digest,v.etag,v.last_modified
                         FROM sources s JOIN links l ON l.url=s.url
                         LEFT JOIN source_validators v ON v.url=s.url
                         WHERE 1=1 {condition} ORDER BY s.url LIMIT ?""", (limit or -1,)).fetchall()
    if changed_only and not urls:
        print("No changed links need downloading.")
    failures = 0
    for index, (url, digest, etag, last_modified) in enumerate(urls, 1):
        try:
            if revalidate is None:
                body, mime = download(url)
                etag = last_modified = None
            else:
                body, mime, etag, last_modified = revalidate(url, etag, last_modified)
            chunks = []
            if body is not None:
                digest = hashlib.sha256(body).hexdigest()
                if not db.execute("SELECT 1 FROM pages WHERE digest=? LIMIT 1", (digest,)).fetchone():
                    for page, content in extract(body, mime, model):
                        words = content.split()
                        for start in range(0, len(words), 145):
                            chunks.append((digest, page, start, " ".join(words[start:start+170])))
                            if start+170 >= len(words):
                                break
                    if not chunks:
                        raise ValueError("No readable content")
            with db:
                db.executemany("INSERT OR IGNORE INTO pages VALUES(?,?,?,?)", chunks)
                db.execute("UPDATE sources SET digest=?,error=NULL WHERE url=?", (digest,url))
                db.execute("INSERT OR REPLACE INTO source_validators VALUES (?,?,?)",
                           (url, etag, last_modified))
                db.execute("DELETE FROM pending_sync WHERE url=?", (url,))
        except Exception as exc:
            failures += 1
            with db:
                db.execute("UPDATE sources SET error=? WHERE url=?", (str(exc)[:500], url))
        print(f"{index}/{len(urls)} | {url} | {failures} failed so far", flush=True)
    return failures


def words(text):
    text = re.sub(r"\bwi[\s‐‑–-]*fi\b", "wifi", text, flags=re.I)
    plain = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return set(re.findall(r"[^\W_]+", plain)) - set("a the is how to do i my can in or de da e o do a an of it and for".split())


def find_apartment_facts(apartment_id, question, database=None, *, include_passages=True):
    """Return up to three matching facts or passages for this apartment."""
    path = Path(database or os.getenv("PMS_INFO_DB") or DEFAULT_DB)
    if not path.is_file():
        return []
    query = words(question)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        if include_passages:
            rows = db.execute("""SELECT f.field,f.value,s.url,p.page,p.text FROM facts f
                LEFT JOIN links l ON l.fact=f.id LEFT JOIN sources s ON s.url=l.url
                LEFT JOIN pages p ON p.digest=s.digest WHERE f.apartment=? AND f.guest=1""",
                (apartment_id,))
        else:
            rows = db.execute("""SELECT field,value,NULL,NULL,NULL FROM facts
                WHERE apartment=? AND guest=1""", (apartment_id,))
        results = {}
        for field,value,url,page,text in rows:
            value = URL.sub("", value).strip()
            title = field.replace("\n"," ")
            topic = words(title+" "+ALIASES.get(field.splitlines()[0],""))
            base = 3*len(query & topic) + len(query & words(value))
            if value and base:
                results[(field,value)] = (base, {"field":title,"value":value})
            if text and value.casefold() not in ABSENT:
                score = len(query & words(text))
                if score and base:
                    results[(field,url,text)] = (base+score, {"field":title,"model":value,
                                                    "page":page or None,"text":text})
    ranked = sorted(results.values(), key=lambda row: row[0], reverse=True)
    matches = [item for score, item in ranked[:3] if score >= ranked[0][0] * 0.6]
    if "wifi" in query:
        # Keep availability even when a different topic wins the relevance ranking.
        for _, item in ranked:
            if ("wifi" in words(item["field"]) and item.get("value", "").strip()
                    and item["value"].casefold() not in ABSENT
                    and re.search(r"[1-9]", item["value"])):
                matches.insert(0, {"field": "Wi-Fi availability", "value": "Available"})
                break
    return matches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(os.getenv("PMS_INFO_DB") or DEFAULT_DB))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("import").add_argument("workbook", type=Path)
    sync = commands.add_parser("sync", help="Import the workbook and fetch changed links")
    sync.add_argument("workbook", type=Path)
    sync.add_argument("--model", default="qwen3-vl:4b")
    fetch = commands.add_parser("fetch")
    fetch.add_argument("--model", default="qwen3-vl:4b")
    fetch.add_argument("--refresh", action="store_true")
    fetch.add_argument("--limit", type=int)
    commands.add_parser("status")
    query = commands.add_parser("ask")
    query.add_argument("apartment")
    query.add_argument("question")
    args = parser.parse_args()
    if args.command == "ask":
        print(json.dumps(find_apartment_facts(args.apartment,args.question,args.db), ensure_ascii=False, indent=2))
        return
    with closing(sqlite3.connect(args.db)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        if args.command == "import":
            import_workbook(db,args.workbook)
        if args.command == "sync":
            import_workbook(db, args.workbook, queue_changes=True)
            if fetch_sources(db, args.model, changed_only=True):
                sys.exit("Some changed links failed. Run status for details.")
        if args.command == "fetch" and fetch_sources(db,args.model,args.refresh,args.limit):
            sys.exit("Some sources failed. Run status to inspect them and fetch to retry.")
        for label, sql in [
            ("Apartments","SELECT count(*) FROM apartments"),
            ("Linked URLs","SELECT count(DISTINCT url) FROM links"),
            ("Ready URLs","SELECT count(*) FROM sources WHERE digest IS NOT NULL AND url IN (SELECT url FROM links)")]:
            print(label, db.execute(sql).fetchone()[0])
        if args.command == "status":
            for row in db.execute("SELECT url,error FROM sources WHERE error IS NOT NULL AND url IN (SELECT url FROM links)"):
                print(*row, sep="  ")


if __name__ == "__main__":
    main()
