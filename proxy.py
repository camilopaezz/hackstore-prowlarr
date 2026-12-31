#!/usr/bin/env python3
"""Reverse proxy for hackstore: decrypts acortalink URLs, splits results by quality."""

import logging
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import NamedTuple
from urllib.parse import unquote

import requests
from cachetools import TTLCache, cached
from flask import Flask, Response, request
from selectolax.lexbor import LexborHTMLParser
from urllib3.util import Retry

from decrypt_url import decrypt_acortalink
from tracker_scrape import get_counts

UPSTREAM = os.environ.get("UPSTREAM_URL", "https://hackstore.is").rstrip("/")
# Pages still contain links to the old .fo domain.
SITE_RE = re.compile(
    rf"(?:{re.escape(UPSTREAM)}|(?:https?:)?//(?:www\.)?hackstore\.(?:is|fo))"
    r"""(?:/|(?=["']))""",
    re.I,
)
# Seconds per attempt; a request that times out is tried twice.
TIMEOUT = 10
CACHE_TTL = int(os.environ.get("DETAIL_CACHE_TTL", "3600"))
LISTING_CACHE_TTL = 300
MAX_TIERS = int(os.environ.get("MAX_TIERS", "4"))
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_LANGUAGE = os.environ.get("TMDB_LANGUAGE", "es-MX")
TMDB_TITLE_CACHE_TTL = int(os.environ.get("TMDB_TITLE_CACHE_TTL", "86400"))
# A listing page holds 18 results, so one round of workers covers it.
WORKERS = 18
# Seeders and leechers when no tracker knows a torrent; 0 seeders would be rejected.
FALLBACK_COUNTS = (1, 1)

RESULT_LINK = "#movies-block-main .movie-thumbnail h3 a.movie-title[href][title]"
HEADING = ".accordion__heading.accordion"
# Some pages leave the host out: "https:///s.php?i=...".
ACORTALINK_RE = re.compile(r'https://(?:acortalink\.net)?/s\.php\?i=([^"\']*)')
SOURCE_RE = re.compile(r"\b(WEB-DL|BDRip|BluRay|BRRip|DVDRip|HDRip|WEBRip)\b", re.I)
QUALITY_RE = re.compile(r"\b(4K|2160p|1080p|720p)\b", re.I)
AUDIO_RE = re.compile(r"(Latino|Espa.ol).*?((?:E?-?AC3|AAC|DTS)\s*\d+\.\d+)", re.I)
# "Name (2026)", sometimes followed by an edition. Unknown years are left as "()".
TITLE_RE = re.compile(r"(.*?)\s*(?:\((\d{4})?\)\s*(.*))?", re.S)
QUERY_RE = re.compile(r"(.*?)(?:\s+\(?(\d{4})\)?)?", re.S)

log = logging.getLogger("hackstore")
app = Flask(__name__)
pool = ThreadPoolExecutor(WORKERS)
session = requests.Session()
# The site may close an idle connection just as it gets reused, hence the retry.
# Only for the site: urllib3 logs the URLs it retries, and TMDB's hold the API key.
session.mount(
    UPSTREAM,
    requests.adapters.HTTPAdapter(
        pool_maxsize=WORKERS,
        max_retries=Retry(1, respect_retry_after_header=False),
    ),
)
session.headers["User-Agent"] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
)


class Tier(NamedTuple):
    index: int
    source: str
    quality: str
    size: str
    magnet: str


class Titles(NamedTuple):
    localized: str
    english: str
    year: str | None


def fetch(path, params=None):
    resp = session.get(f"{UPSTREAM}/{path}", params=params, timeout=TIMEOUT)
    resp.raise_for_status()
    if not resp.url.startswith(UPSTREAM):
        log.warning("%s moved to %s: update UPSTREAM_URL", UPSTREAM, resp.url)
    return resp.content


@cached(TTLCache(64, LISTING_CACHE_TTL), lock=Lock())
def fetch_listing(path, params):
    return fetch(path, params)


@cached(TTLCache(256, CACHE_TTL), lock=Lock())
def fetch_detail(path):
    html = fetch(path)
    return html, extract_tiers(html)


def tmdb(path, **params):
    resp = session.get(
        f"https://api.themoviedb.org/3/{path}",
        params={"api_key": TMDB_API_KEY, **params},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


@cached(TTLCache(1024, TMDB_TITLE_CACHE_TTL), lock=Lock())
def tmdb_titles(query, year, kind):
    """Return the Titles of the best TMDB match, or None.

    The search itself runs without a language: searching in Spanish skews the
    results for content with sparse translations (e.g. anime).
    """
    year_param = "first_air_date_year" if kind == "tv" else "primary_release_year"
    results = tmdb(f"search/{kind}", **{"query": query, year_param: year})["results"]
    if not results:
        return None
    key = "name" if kind == "tv" else "title"
    english = results[0][key]
    localized = tmdb(f"{kind}/{results[0]['id']}", language=TMDB_LANGUAGE)[key]
    titles = Titles(localized or english, english, year)
    if not (isinstance(titles.localized, str) and isinstance(english, str)):
        raise TypeError("TMDB returned a title that is not text")
    return titles


def translate_search(params):
    """Swap the search term for its localized title.

    Returns the new params and the Titles searched for, if known.
    """
    if not TMDB_API_KEY or not params.get("s"):
        return params, None
    query, year = QUERY_RE.fullmatch(params["s"].replace("+", " ").strip()).groups()
    kind = "tv" if params.get("post_type") in ("tvshows", "animes") else "movie"
    try:
        titles = tmdb_titles(query, year, kind)
    except (requests.RequestException, KeyError, TypeError) as exc:
        # The exception text contains the URL, and with it the API key.
        log.warning("TMDB lookup failed for %r: %s", query, type(exc).__name__)
        return params, None
    if not titles:
        return params, None
    log.info("searching %r as %r", params["s"], titles.localized)
    return {**params, "s": titles.localized}, titles


def find_panel(heading):
    """Return the download panel that belongs to a quality heading."""
    node = heading.next
    while node and not node.is_element_node:
        node = node.next
    if node and "panel" in (node.attributes.get("class") or "").split():
        return node
    return None


def decrypt_match(match):
    try:
        return decrypt_acortalink(match[1])
    except ValueError:
        return match[0]


def extract_magnet(panel):
    """Return the magnet behind the link Prowlarr would download, or ""."""
    link = panel.css_first("table.newtab a.btn-slide[href]")
    url = ACORTALINK_RE.sub(decrypt_match, link.attrs["href"] or "") if link else ""
    return url if url.startswith("magnet:") else ""


def extract_tiers(html):
    """List the distinct quality tiers offered on a detail page."""
    tiers = {}
    for index, heading in enumerate(LexborHTMLParser(html).css(HEADING)):
        text = " ".join(heading.text().split())
        source = SOURCE_RE.search(text)
        quality = QUALITY_RE.search(text)
        audio = AUDIO_RE.search(text)
        source = source[0] if source else ""
        quality = quality[0] if quality else ""
        if quality.lower() == "4k":
            quality = "2160p"  # Radarr and Sonarr read "WEB-DL.4K" as 480p.
        panel = find_panel(heading)
        size = panel.css_first("td.fuente-td") if panel else None
        size = size.text(strip=True) if size else ""
        magnet = extract_magnet(panel) if panel else ""
        # Audio only tells tiers apart; titles always say Latino.
        key = (source, quality, audio and audio.groups())
        tiers.setdefault(key, Tier(index, source, quality, size, magnet))
    return list(tiers.values())


def result_tiers(path):
    # Only movie pages carry downloads; series and anime pages just list episodes.
    if not path.startswith("peliculas/"):
        return []
    try:
        return fetch_detail(path)[1][:MAX_TIERS]
    except requests.RequestException as exc:
        log.warning("could not load %s: %s", path, exc)
        return []


def normalize(name):
    """Reduce a name to its letters and digits, without accents or case."""
    decomposed = unicodedata.normalize("NFKD", name.casefold())
    return "".join(filter(str.isalnum, decomposed))


def is_searched_title(name, year, titles):
    """Tell whether a result is the title searched for.

    The site often appends a subtitle ("John Wick: Otro Día Para Matar"). That
    also fits spin-offs, so it only counts when the year matches too.
    """
    wanted = {normalize(titles.localized), normalize(titles.english)}
    if normalize(name) in wanted:
        return True
    if not year or year != titles.year:
        return False
    parts = name.split(":")
    return any(normalize("".join(parts[:i])) in wanted for i in range(1, len(parts)))


def has_searched_title(html, titles):
    for link in LexborHTMLParser(html).css(RESULT_LINK):
        name, year, _ = TITLE_RE.fullmatch((link.attrs["title"] or "").strip()).groups()
        if titles.year in (None, year) and is_searched_title(name, year, titles):
            return True
    return False


def search_listing(path, params, titles):
    """Fetch a listing, searching in English if the localized title finds nothing."""
    html = fetch_listing(path, tuple(params.items()))
    if (
        not titles
        or normalize(titles.localized) == normalize(titles.english)
        or has_searched_title(html, titles)
    ):
        return html
    try:
        english = fetch_listing(path, tuple({**params, "s": titles.english}.items()))
    except requests.RequestException as exc:
        log.warning("English search for %r failed: %s", titles.english, exc)
        return html
    return english if has_searched_title(english, titles) else html


def build_title(raw_title, titles=None, source="", quality=""):
    """Build a release name, in English if the result is the title searched for."""
    name, year, edition = TITLE_RE.fullmatch(raw_title.strip()).groups()
    if titles and is_searched_title(name, year, titles):
        name = titles.english
    name = " ".join(name.replace(":", "").split())
    return ".".join(filter(None, (name, year, edition, source, quality, "Latino")))


def enrich_listing(html, titles=None):
    """Replace every result with one copy per quality tier."""
    tree = LexborHTMLParser(html)
    links = tree.css(RESULT_LINK)
    paths = [
        unquote(SITE_RE.sub("", a.attrs["href"] or "", count=1)).lstrip("/")
        for a in links
    ]
    all_tiers = list(pool.map(result_tiers, paths))
    magnets = [t.magnet for tiers in all_tiers for t in tiers if t.magnet]
    counts = get_counts(magnets)
    log.info("seeder counts for %d of %d magnets", len(counts), len(magnets))
    for link, tiers in zip(links, all_tiers, strict=True):
        raw_title, href = link.attrs["title"] or "", link.attrs["href"]
        if not tiers:
            link.attrs["title"] = build_title(raw_title, titles)
            continue
        card = link.parent
        while "movie-thumbnail" not in (card.attributes.get("class") or ""):
            card = card.parent
        for tier in tiers:
            link.attrs["title"] = build_title(
                raw_title, titles, tier.source, tier.quality
            )
            link.attrs["href"] = f"{href}?_tier={tier.index}"
            link.attrs["data-size"] = tier.size
            seeders, leechers = counts.get(tier.magnet, FALLBACK_COUNTS)
            link.attrs["data-seeders"] = str(seeders)
            link.attrs["data-leechers"] = str(leechers)
            card.insert_before(card)
        card.decompose()
    return tree.html


def filter_detail(html, tier_index):
    """Drop every quality section except the requested one."""
    tree = LexborHTMLParser(html)
    headings = tree.css(HEADING)
    if tier_index < len(headings):
        del headings[tier_index]
        for heading in headings:
            if panel := find_panel(heading):
                panel.decompose()
            heading.decompose()
    return tree.html


def rewrite_html(html, base_url):
    """Point site links at the proxy and replace acortalink URLs with real ones."""
    html = SITE_RE.sub(f"{base_url}/", html)
    return ACORTALINK_RE.sub(decrypt_match, html)


@app.errorhandler(requests.RequestException)
def upstream_error(exc):
    log.warning("upstream error: %s", exc)
    resp = exc.response
    return Response("Upstream error", resp.status_code if resp is not None else 502)


@app.get("/", defaults={"path": ""})
@app.get("/<path:path>")
def proxy(path):
    params = request.args.to_dict()
    if "_tier" in params:
        if not params["_tier"].isdecimal():
            return Response("Invalid tier", 400)
        html = filter_detail(fetch_detail(path)[0], int(params["_tier"]))
    elif path.rstrip("/") in ("peliculas", "series", "animes") or "s" in params:
        params, titles = translate_search(params)
        html = search_listing(path, params, titles)
        html = enrich_listing(html, titles)
    else:
        resp = session.get(f"{UPSTREAM}/{path}", params=params, timeout=TIMEOUT)
        content_type = resp.headers.get("Content-Type", "")
        if "text/html" not in content_type:
            return Response(resp.content, resp.status_code, content_type=content_type)
        return rewrite_html(resp.text, request.host_url.rstrip("/")), resp.status_code
    return rewrite_html(html, request.host_url.rstrip("/"))


if __name__ == "__main__":
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    log.info("TMDB translation %s", "enabled" if TMDB_API_KEY else "disabled")
    log.info("proxying %s on port 7070", UPSTREAM)
    serve(app, host="0.0.0.0", port=7070)
