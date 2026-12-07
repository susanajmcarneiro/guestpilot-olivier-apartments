"""Store and search guest-facing apartment guides. Run with --help for commands."""

import argparse
import hashlib
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from io import BytesIO
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS guides (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    keywords TEXT NOT NULL,
    pdf BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS passages (
    guide_id TEXT NOT NULL REFERENCES guides(id),
    page INTEGER,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS apartment_guides (
    apartment_id TEXT NOT NULL,
    guide_id TEXT NOT NULL REFERENCES guides(id),
    PRIMARY KEY (apartment_id, guide_id)
);
"""
STOP_WORDS = set("""
about again and any are can could did does for from getting going have help how
into just like may much need out please should some that the them then there
these they this those use using want was were what when where which who will
with would you your apartment guide instructions manual thanks thank
ainda ajuda aqui como com das dos ela ele esta este isso mais meu minha muito
onde para pelo pode podem porque posso qual quando que quem quero sao tem ter
uma usar voce voces
""".split())


def database_path():
    default = Path(__file__).resolve().with_name("apartment_guides.sqlite3")
    return Path(os.getenv("PMS_GUIDES_DB", str(default))).expanduser()


def terms(text):
    plain = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    words = re.findall(r"[^\W_]+", plain)
    return {word for word in words if len(word) > 2 or word == "ac"} - STOP_WORDS


def extract_passages(pdf, transcript):
    if transcript:
        pages = [(None, transcript.read_text(encoding="utf-8"))]
    else:
        from pypdf import PdfReader

        pages = [
            (number, page.extract_text() or "")
            for number, page in enumerate(PdfReader(BytesIO(pdf)).pages, start=1)
        ]
    passages = []
    for page, text in pages:
        words = text.split()
        for start in range(0, len(words), 140):
            chunk = words[start:start + 170]
            passages.append((page, " ".join(chunk)))
            if start + 170 >= len(words):
                break
    if not passages:
        raise ValueError("No readable text. Supply a reviewed transcript with --text.")
    return passages


def _link_apartments(db, guide_id, apartment_ids):
    db.executemany(
        "INSERT OR IGNORE INTO apartment_guides VALUES (?, ?)",
        [(apartment_id, guide_id) for apartment_id in apartment_ids],
    )


def add_guide(pdf_file, apartment_ids, title=None, keywords="", transcript=None):
    pdf = pdf_file.read_bytes()
    guide_id = hashlib.sha256(pdf).hexdigest()
    with closing(sqlite3.connect(database_path())) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
        exists = db.execute("SELECT 1 FROM guides WHERE id = ?", (guide_id,)).fetchone()
        if not exists:
            # Another import may save the same PDF while this one extracts its text.
            passages = extract_passages(pdf, transcript)
            inserted = db.execute(
                "INSERT OR IGNORE INTO guides VALUES (?, ?, ?, ?)",
                (guide_id, title or pdf_file.stem.replace("_", " "), keywords, pdf),
            )
            if inserted.rowcount:
                db.executemany(
                    "INSERT INTO passages VALUES (?, ?, ?)",
                    [(guide_id, page, text) for page, text in passages],
                )
        _link_apartments(db, guide_id, apartment_ids)
    return guide_id


def link_guide(guide_id, apartment_ids):
    with closing(sqlite3.connect(database_path().resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        if not db.execute("SELECT 1 FROM guides WHERE id = ?", (guide_id,)).fetchone():
            raise ValueError(f"Unknown guide ID: {guide_id}")
        _link_apartments(db, guide_id, apartment_ids)


def find_passages(apartment_id, question):
    query = terms(question)
    path = database_path()
    if not query or not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """
            SELECT guides.id, guides.title, guides.keywords, passages.page, passages.text
            FROM apartment_guides
            JOIN guides ON guides.id = apartment_guides.guide_id
            JOIN passages ON passages.guide_id = guides.id
            WHERE apartment_guides.apartment_id = ?
            ORDER BY passages.rowid
            """,
            (apartment_id,),
        ).fetchall()
    passage_matches = []
    first_passage_by_topic = {}
    guides_with_matching_text = set()
    for guide_id, title, keywords, page, passage in rows:
        topic_matches = len(query & terms(f"{title} {keywords}"))
        text_matches = len(query & terms(passage))
        excerpt = {"guide": title, "page": page, "text": passage}
        if text_matches:
            guides_with_matching_text.add(guide_id)
            passage_matches.append((2 * text_matches + topic_matches, excerpt))
        elif topic_matches:
            first_passage_by_topic.setdefault(guide_id, (topic_matches, excerpt))

    # A title or translated keyword can identify a guide with no matching passage.
    passage_matches.extend(
        match for guide_id, match in first_passage_by_topic.items()
        if guide_id not in guides_with_matching_text
    )
    passage_matches.sort(key=lambda match: match[0], reverse=True)
    return [excerpt for _, excerpt in passage_matches[:3]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="Index one PDF and link it to apartments")
    add.add_argument("pdf", type=Path)
    add.add_argument("apartments", nargs="+")
    add.add_argument("--title")
    add.add_argument("--keywords", default="")
    add.add_argument("--text", type=Path, help="Reviewed UTF-8 transcript to index instead of extracting PDF text")
    link = commands.add_parser("link", help="Link an existing guide to more apartments")
    link.add_argument("guide_id")
    link.add_argument("apartments", nargs="+")
    args = parser.parse_args()
    try:
        if args.command == "add":
            print(add_guide(args.pdf, args.apartments, args.title, args.keywords, args.text))
        else:
            link_guide(args.guide_id, args.apartments)
            print(f"Linked {args.guide_id} to {', '.join(args.apartments)}")
    except Exception as exc:
        parser.exit(1, f"Could not save guide: {exc}\n")


if __name__ == "__main__":
    main()
