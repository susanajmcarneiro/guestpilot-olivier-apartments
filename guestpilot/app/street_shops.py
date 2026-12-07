"""Find named shops on the same street using a city-wide OpenStreetMap query."""
import json
import os
import re
import unicodedata
from functools import lru_cache
from time import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def words(value):
    text = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in text if not unicodedata.combining(c))))


@lru_cache(maxsize=32)
def city_shops(city, key, category, day):
    # The remote request contains the municipality and business category only.
    area = json.dumps(city, ensure_ascii=False)
    query = (f'[out:json][timeout:18];area["boundary"="administrative"]["admin_level"="7"]'
             f'["name"={area}]->.city;nwr(area.city)["{key}"="{category}"]["name"]["addr:street"];out tags;')
    url = "https://overpass-api.de/api/interpreter?" + urlencode({"data": query})
    with urlopen(Request(url, headers={"User-Agent": "OlivierApartments/1.0"}), timeout=24) as response:
        payload = json.load(response)
    if "remark" in payload:
        raise ValueError("Incomplete map response")
    return payload["elements"]


def directory_matches(address, categories):
    from pathlib import Path
    street, _, city = address.partition(",")
    city = re.sub(r"^\s*\d{4}-\d{3}\s*", "", city.split(",")[-1]).strip()
    street = words(re.sub(r"\s+\d+\s*[A-Za-z]?\s*$", "", street))
    path = Path(os.getenv("PMS_LOCAL_DIRECTORY") or Path(__file__).with_name("local_directory.json"))
    directory = json.loads(path.read_text(encoding="utf-8"))
    matches = []
    for row in directory["records"]:
        if (row["category"] in categories and words(row["city"]) == words(city)
                and words(row["address"].split(",")[0]) == street):
            matches.append({"name": row["name"], "facts": [{"kind":"alternative",
                "url":directory["source"], "text":f"{row['name']} at {row['address']}, {city}. "
                f"Business category: {row['category']}. On the apartment's street. Stock, hours and closest ranking unknown."}]})
    return matches[:2]


def same_street(address, tag):
    if not isinstance(tag, str) or not re.fullmatch(r"(amenity|shop)=[a-z_]{2,40}", tag):
        return []
    parts = address.split(",")
    if len(parts) < 2:
        return []
    city = re.sub(r"^\s*\d{4}-\d{3}\s*", "", parts[-1]).strip()
    street = words(re.sub(r"\s+\d+\s*[A-Za-z]?\s*$", "", parts[0]))
    key, category = tag.split("=")
    if not city or not street:
        return []
    rows = city_shops(city, key, category, int(time() // 86400))
    results = []
    for row in rows:
        t = row["tags"]
        if words(t.get("addr:street", "")) != street or not t.get("addr:housenumber"):
            continue
        url = f"https://www.openstreetmap.org/{row['type']}/{row['id']}"
        results.append({"name": t["name"], "facts": [{"kind": "alternative", "url": url,
            "text": f"{category} on the apartment's street: {t['addr:street']} {t['addr:housenumber']}. "
                    "A place to try. Stock, opening hours and nearest ranking are unknown."}]})
    return results[:2]
