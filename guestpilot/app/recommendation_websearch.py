"""Read public search results and their source pages for a local question."""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urljoin, urlsplit, parse_qs
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from urllib.error import HTTPError, URLError
from http.client import HTTPException
from ssl import SSLCertVerificationError, create_default_context
from lxml import html, etree
from apartment_spreadsheet import PublicRedirect, check_url


def open_search(request):
    context = create_default_context()
    try:
        import certifi
    except ImportError:
        pass
    else:
        context.load_verify_locations(certifi.where())
    check_url(request.full_url)
    return build_opener(ProxyHandler({}), PublicRedirect(), HTTPSHandler(context=context)).open(request, timeout=15)


def fetch(url):
    check_url(url)
    with build_opener(ProxyHandler({}), PublicRedirect()).open(Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                                             timeout=10) as response:
        if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml", "application/pdf"}:
            raise ValueError("Expected HTML")
        if response.headers.get_content_type() == "application/pdf":
            import pymupdf
            body = response.read(12_000_001)
            if len(body) > 12_000_000:
                raise ValueError("PDF exceeds size limit")
            with pymupdf.open(stream=body, filetype="pdf") as document:
                return response.geturl(), " ".join(page.get_text() for page in document)
        return response.geturl(), html.fromstring(response.read(2_000_000))


def source(row):
    try:
        url, root = fetch(row["href"])
        if isinstance(root, str):
            body = " ".join(root.split())
        else:
            for node in root.xpath("//script|//style|//nav|//footer|//noscript"):
                node.drop_tree()
            body = " ".join(" ".join(root.itertext()).split())
        if urlsplit(url).hostname == "search.brave.com":
            return row
        return {"url": url, "text": body[:48000] if isinstance(root, str) else body[:18000], "title": row["title"], "kind": "page"}
    except (OSError, ValueError, RuntimeError, HTTPException, etree.LxmlError):
        return row


def brave(query, location):
    endpoint = "https://search.brave.com/search?" + urlencode({"q": query + " " + location})
    # Fixed search provider. Destination pages use the public-URL checks in fetch().
    with open_search(Request(endpoint, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})) as result:
        root = html.fromstring(result.read(3_000_000))
    rows = []
    for item in root.xpath('//*[@data-type="web"]'):
        titles = item.xpath('.//*[@class and contains(@class,"search-snippet-title")]')
        if not titles:
            continue
        links = titles[0].xpath('ancestor::a[1]/@href')
        snippets = item.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," generic-snippet ")]')
        if links and snippets:
            href = urljoin(endpoint, links[0])
            rows.append({"title": titles[0].text_content(), "href": href,
                         "url": href, "kind": "search excerpt",
                         "text": " ".join(snippets[0].text_content().split())})
    return rows


def duckduckgo(query, location):
    endpoint = "https://html.duckduckgo.com/html/?" + urlencode({"q": query + " " + location})
    with open_search(Request(endpoint, headers={"User-Agent": "Mozilla/5.0"})) as result:
        root = html.fromstring(result.read(3_000_000))
    rows = []
    for item in root.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," result ")]'):
        links = item.xpath('.//a[contains(@class,"result__a")]')
        snippets = item.xpath('.//*[contains(@class,"result__snippet")]')
        if links and snippets:
            href = urljoin(endpoint, links[0].get("href", ""))
            if urlsplit(href).hostname in ("html.duckduckgo.com", "duckduckgo.com"):
                href = parse_qs(urlsplit(href).query).get("uddg", [""])[0]
            if href.startswith(("http://", "https://")):
                rows.append({"title": links[0].text_content(), "href": href, "url": href,
                             "text": snippets[0].text_content(), "kind": "search excerpt"})
    return rows


def duckduckgo_lite(query, location):
    endpoint = "https://lite.duckduckgo.com/lite/?" + urlencode({"q": query + " " + location})
    with open_search(Request(endpoint, headers={"User-Agent": "Mozilla/5.0"})) as result:
        root = html.fromstring(result.read(3_000_000))
    rows = []
    for link in root.xpath('//a[@class="result-link"]'):
        href = urljoin(endpoint, link.get("href", ""))
        if urlsplit(href).hostname in {"lite.duckduckgo.com", "duckduckgo.com"}:
            href = parse_qs(urlsplit(href).query).get("uddg", [""])[0]
        if not href.startswith(("http://", "https://")):
            continue
        description = link.xpath('ancestor::tr[1]/following-sibling::tr[1]//td[@class="result-snippet"]')
        rows.append({"title": link.text_content().strip(), "href": href, "url": href,
                     "kind": "search excerpt",
                     "text": description[0].text_content().strip() if description else ""})
    return rows


def search(query, location):
    failures = []
    for provider in (duckduckgo_lite, brave, duckduckgo):
        try:
            rows = provider(query, location)
            if rows:
                break
            reason = "sem resultados legíveis"
        except HTTPError as exc:
            reason = f"HTTP {exc.code}"
        except (OSError, HTTPException, ValueError, etree.LxmlError) as exc:
            cause = getattr(exc, "reason", exc)
            if isinstance(cause, SSLCertVerificationError):
                reason = "falha na verificação do certificado TLS"
            elif isinstance(cause, TimeoutError):
                reason = "tempo de espera excedido"
            else:
                reason = type(cause).__name__
        failures.append(f"{provider.__name__.title()} ({reason})")
    else:
        raise OSError("Pesquisa pública indisponível: " + ", ".join(failures))
    with ThreadPoolExecutor(max_workers=5) as pool:
        pages = [page for page in pool.map(source, rows[:5]) if page]
    # Open search-discovered URLs first, including through the public text reader
    # when a result could only be read as a snippet.
    excerpts = [p for p in pages if p["kind"] == "search excerpt"]
    expanded = official_pages([p["url"] for p in excerpts])
    by_url = {p["url"]: p for p in expanded}
    return [dict(by_url[p["url"]], title=p["title"]) if p["url"] in by_url else p for p in pages]


def official_pages(urls):
    """Fetch candidate pages. The model's candidate URL alone provides no evidence."""
    def read(url):
        import re
        if not isinstance(url, str) or not re.fullmatch(
                r"https://(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(?:/[^\s?#]*)?", url):
            return None
        row = {"href": url, "url": url, "title": "", "text": ""}
        page = source(row)
        if len(page["text"]) > 80:
            return page
        try:
            # Fetch a public text rendition when a site needs JavaScript.
            with open_search(Request("https://r.jina.ai/" + url)) as response:
                raw = response.read(180000).decode("utf-8", "replace")
            _, marker, body = raw.partition("Markdown Content:")
            if marker and len(body.strip()) > 80:
                # Keep link labels. Long image asset URLs can bury the actual menu.
                body = re.sub(r"!\[[^\]]*\]\([^\s]+?\)(?=\s|\]|$)", " ", body)
                body = re.sub(r"\[([^\[\]]+)\]\(https?://[^\s]+?\)(?=\s|$)", r"\1", body)
                return {"url": url, "text": body.strip()[:30000], "kind": "page"}
        except (OSError, ValueError, HTTPException):
            pass
        return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [page for page in pool.map(read, urls[:4]) if page]


def map_features(**params):
    import json
    url = "https://photon.komoot.io/api/?" + urlencode(params)
    with open_search(Request(url, headers={"User-Agent": "OlivierApartments/1.0"})) as response:
        return json.load(response)["features"]


def map_candidates(location, terms):
    """Look up a public street, then rank named map results by straight-line distance."""
    from math import cos, hypot, radians
    import re
    if not location or not terms:
        return []
    origins = map_features(q=location, limit=3)
    # Postcodes may vary along one street. Match the street and town themselves.
    def normalized(value):
        import unicodedata
        chars = unicodedata.normalize("NFKD", value.casefold())
        return " ".join(re.findall(r"[^\W_]+", "".join(c for c in chars if not unicodedata.combining(c))))

    parts = location.split(",")
    street = normalized(re.sub(r"\s+\d+[A-Za-z]?\s*$", "", parts[0]))
    city = normalized(re.sub(r"\b\d{4}-\d{3}\b", "", parts[-1])) if len(parts) > 1 else ""
    origin = None
    for feature in origins:
        props = feature["properties"]
        if city and city not in {normalized(props.get(k) or "") for k in ("city", "town", "county")}:
            continue
        if street in {normalized(props.get(k) or "") for k in ("street", "name")}:
            origin = feature
            break
    if not origin:
        return []
    lon, lat = origin["geometry"]["coordinates"]
    scale = max(cos(radians(lat)), 0.01)
    dy = 0.027
    dx = dy / scale
    bbox = f"{lon-dx},{lat-dy},{lon+dx},{lat+dy}"
    rows = {}
    for term in terms[:2]:
        try:
            features = map_features(q=term, lon=lon, lat=lat, limit=35, bbox=bbox)
        except (OSError, ValueError, KeyError, HTTPException):
            continue
        for f in features:
            p = f["properties"]
            kind = {"N": "node", "W": "way", "R": "relation"}.get(p.get("osm_type"))
            if not (kind and p.get("osm_id") and p.get("name") and p.get("street")):
                continue
            if p.get("osm_key") in {"place", "highway", "boundary", "building"}:
                continue
            x, y = f["geometry"]["coordinates"]
            distance = hypot((x-lon)*scale, y-lat)*111200
            if distance > 3000:
                continue
            url = f"https://www.openstreetmap.org/{kind}/{p['osm_id']}"
            address = " ".join(filter(None, (p["street"], p.get("housenumber"))))
            rows[url] = {"name": p["name"], "address": address, "category": p.get("osm_value"),
                         "url": url, "distance_m_straight_line": round(distance)}
    return sorted(rows.values(), key=lambda row: row["distance_m_straight_line"])[:8]
