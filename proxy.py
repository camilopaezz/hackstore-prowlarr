#!/usr/bin/env python3
"""Reverse proxy for hackstore.is — decrypts acortalink URLs and rewrites HTML."""

import contextlib
import copy
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, Response, request

from decrypt_url import decrypt_acortalink
from tracker_scrape import get_counts

app = Flask(__name__)

UPSTREAM = os.environ.get("UPSTREAM_URL", "https://hackstore.is").rstrip("/")
UPSTREAM_HOST = urlparse(UPSTREAM).netloc
# Hosts whose links are rewritten to the proxy; pages still contain old .fo links.
SITE_HOSTS = {
    UPSTREAM_HOST,
    "hackstore.is",
    "www.hackstore.is",
    "hackstore.fo",
    "www.hackstore.fo",
}
CACHE_TTL = int(os.environ.get("DETAIL_CACHE_TTL", "3600"))
MAX_TIERS = int(os.environ.get("MAX_TIERS", "4"))
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_LANGUAGES = os.environ.get("TMDB_LANGUAGES", "es-MX,es")
TMDB_TITLE_CACHE_TTL = int(os.environ.get("TMDB_TITLE_CACHE_TTL", "86400"))
UPSTREAM_TIMEOUT = 20
# Seeders, leechers when no tracker knows a torrent; 0 seeders would be rejected.
FALLBACK_COUNTS = (1, 1)

_detail_cache = {}
_cache_lock = threading.Lock()
_tmdb_cache = {}
_last_sweep = 0.0
_SWEEP_INTERVAL = 300


def _maybe_sweep_caches():
    global _last_sweep
    now = time.time()
    if now - _last_sweep < _SWEEP_INTERVAL:
        return
    _last_sweep = now
    with _cache_lock:
        for cache in (_detail_cache, _tmdb_cache):
            expired = [k for k, v in cache.items() if now >= v.get("expires", 0)]
            for k in expired:
                del cache[k]


# Some hackstore pages leave the host out: "https:///s.php?i=...".
ACORTALINK_PREFIX = r"https://(?:acortalink\.net)?/s\.php\?i="
ACORTALINK_URL_RE = re.compile(ACORTALINK_PREFIX + r"(?P<encoded>.*)", re.IGNORECASE)
ACORTALINK_RE = re.compile(
    r'(?P<prefix><a\b[^>]*\shref=)(?P<quote>["\'])'
    + ACORTALINK_PREFIX
    + r'(?P<encoded>[^"\']*)(?P=quote)',
    re.IGNORECASE,
)

ATTRIBUTE_URL_RE = re.compile(
    r"""(\b(?:src|href|action)=["'])([^"']*)""", re.IGNORECASE
)

HEADING_SOURCE_RE = re.compile(
    r"\b(WEB-DL|BDRip|BluRay|BRRip|DVDRip|HDRip|WEBRip)\b", re.I
)
HEADING_QUALITY_RE = re.compile(r"\b(4K|2160p|1080p|720p)\b", re.I)
HEADING_AUDIO_RE = re.compile(
    r"(Latino|Espa.ol).*?((?:E?-?AC3|AAC|DTS)\s*\d+\.\d+)", re.I
)
MOVIE_TITLE_YEAR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)$")


def parse_heading(heading_text):
    source = ""
    sm = HEADING_SOURCE_RE.search(heading_text)
    if sm:
        source = sm.group(1)

    quality = ""
    qm = HEADING_QUALITY_RE.search(heading_text)
    if qm:
        q = qm.group(1)
        # Radarr/Sonarr read "WEB-DL.4K" as 480p, so always emit 2160p.
        if q.upper() in ("2160P", "4K"):
            q = "2160p"
        quality = q

    audio = "Latino"
    am = HEADING_AUDIO_RE.search(heading_text)
    if am:
        audio = f"{am.group(1)} {am.group(2)}"

    return {"source": source, "quality": quality, "audio": audio}


def translate_query(query, post_type):
    """Translate an English query to Latin-American Spanish via TMDB API.

    Two-step approach to avoid skewed search results when using non-English
    languages for content with sparse translations (e.g. anime):
      1. Search TMDB without language param → get the correct TMDB ID
      2. Fetch /movie/{id} or /tv/{id} with language={es-MX} → get title

    Cached at two levels:
      - TMDB ID lookup: per (query, post_type) — shared across languages
      - Translated title: per (query, post_type, lang)
    Falls back to the original query on any error or if no match is found.
    """
    if not TMDB_API_KEY or not query:
        if not TMDB_API_KEY:
            print(f"[tmdb] skipped (no API key) for {query!r}", flush=True)
        return query

    languages = [lang.strip() for lang in TMDB_LANGUAGES.split(",") if lang.strip()]
    if not languages:
        return query

    if post_type in ("tvshows", "animes"):
        search_endpoint = "/search/tv"
        detail_endpoint = "/tv"
        result_key = "name"
    else:
        search_endpoint = "/search/movie"
        detail_endpoint = "/movie"
        result_key = "title"

    # Step 1: Resolve TMDB ID (once, shared across all languages)
    id_cache_key = f"__id__{query}|{post_type}"
    tmdb_id = None

    with _cache_lock:
        id_entry = _tmdb_cache.get(id_cache_key)
        if id_entry and time.time() < id_entry.get("expires", 0):
            tmdb_id = id_entry["tmdb_id"]

    if tmdb_id is None:
        try:
            resp = requests.get(
                f"https://api.themoviedb.org/3{search_endpoint}",
                params={"api_key": TMDB_API_KEY, "query": query},
                timeout=10,
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])

            if not results:
                print(f"[tmdb] no TMDB match for {query!r} ({post_type})", flush=True)
                for lang in languages:
                    with _cache_lock:
                        _tmdb_cache[f"{query}|{post_type}|{lang}"] = {
                            "expires": time.time() + TMDB_TITLE_CACHE_TTL,
                            "title": "",
                        }
                return query

            tmdb_id = results[0]["id"]
            english_title = results[0].get("title") or results[0].get("name", "")
            with _cache_lock:
                _tmdb_cache[id_cache_key] = {
                    "expires": time.time() + TMDB_TITLE_CACHE_TTL,
                    "tmdb_id": tmdb_id,
                    "english_title": english_title,
                }
        except Exception as e:
            print(f"[tmdb] ID lookup error for {query!r}: {e}", flush=True)
            return query

    # Step 2: Fetch localized title for each language
    for lang in languages:
        title_cache_key = f"{query}|{post_type}|{lang}"
        with _cache_lock:
            cached = _tmdb_cache.get(title_cache_key)
            if cached and time.time() < cached["expires"]:
                title = cached["title"]
                if title and title.lower() != query.lower():
                    return title
                continue

        try:
            resp = requests.get(
                f"https://api.themoviedb.org/3{detail_endpoint}/{tmdb_id}",
                params={"api_key": TMDB_API_KEY, "language": lang},
                timeout=10,
            )
            resp.raise_for_status()
            title = resp.json().get(result_key, "")

            with _cache_lock:
                _tmdb_cache[title_cache_key] = {
                    "expires": time.time() + TMDB_TITLE_CACHE_TTL,
                    "title": title,
                }

            if title and title.lower() != query.lower():
                print(
                    f"[tmdb] resolved via lang={lang}: {query!r} → {title!r}",
                    flush=True,
                )
                return title
        except Exception as e:
            print(f"[tmdb] error for {query!r} (lang={lang}): {e}", flush=True)
            continue

    return query


def get_english_title(query, post_type):
    """Return the cached original English title from a prior translate_query call."""
    if not TMDB_API_KEY or not query:
        return ""
    cache_key = f"__id__{query}|{post_type}"
    with _cache_lock:
        cached = _tmdb_cache.get(cache_key)
        if cached and time.time() < cached.get("expires", 0):
            return cached.get("english_title", "")
    return ""


def extract_magnet(panel):
    """Return the magnet behind the link Prowlarr would download, or ""."""
    link = panel.select_one("table.newtab a.btn-slide") if panel else None
    href = link.get("href", "") if link else ""
    if m := ACORTALINK_URL_RE.fullmatch(href):
        try:
            href = decrypt_acortalink(m.group("encoded"))
        except ValueError:
            return ""
    return href if href.startswith("magnet:") else ""


def extract_tiers(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    headings = soup.select(".accordion__heading.accordion")
    tiers = []
    seen = set()
    for i, heading in enumerate(headings):
        text = heading.get_text(" ", strip=True)
        if not text:
            continue
        tier = parse_heading(text)
        key = (tier["source"], tier["quality"], tier["audio"])
        if key in seen:
            continue
        seen.add(key)
        tier["_heading_idx"] = i
        panel = heading.find_next_sibling("div", class_="panel")
        size_td = panel.select_one("td.fuente-td") if panel else None
        tier["size"] = size_td.get_text(strip=True) if size_td else ""
        tier["magnet"] = extract_magnet(panel)
        tiers.append(tier)
    return tiers


def build_enriched_title(raw_title, tier):
    m = MOVIE_TITLE_YEAR_RE.match(raw_title.strip())
    if not m:
        return raw_title
    name = m.group(1).replace(":", "").replace("  ", " ").strip()
    year = m.group(2)
    parts = [name, year]
    src = tier.get("source", "")
    q = tier.get("quality", "")
    if src:
        parts.append(src)
    if q:
        parts.append(q)
    parts.append("Latino")
    return ".".join(parts)


def _prefetch_details(urls):
    def _fetch_one(url):
        if not url.startswith(("http://", "https://")):
            url = UPSTREAM.rstrip("/") + "/" + url.lstrip("/")
        with _cache_lock:
            cached = _detail_cache.get(url)
            if cached and time.time() < cached["expires"]:
                return
        try:
            resp = requests.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    ),
                    "Accept-Encoding": "gzip, deflate",
                },
                timeout=UPSTREAM_TIMEOUT,
            )
            if "text/html" in resp.headers.get("Content-Type", "").lower():
                tiers = extract_tiers(resp.text)
            else:
                tiers = []
        except Exception:
            return
        with _cache_lock:
            _detail_cache[url] = {
                "expires": time.time() + CACHE_TTL,
                "tiers": tiers,
            }

    urls = list(set(urls))
    if not urls:
        return
    with ThreadPoolExecutor(max_workers=min(len(urls), 10)) as executor:
        futures = {executor.submit(_fetch_one, u): u for u in urls}
        for future in as_completed(futures):
            with contextlib.suppress(Exception):
                future.result()


def enrich_listing_page(html_text, english_title=""):
    soup = BeautifulSoup(html_text, "html.parser")
    thumbs = soup.select("#movies-block-main .movie-thumbnail")
    if not thumbs:
        return html_text

    before = len(thumbs)

    detail_urls = []
    for thumb in thumbs:
        a_tag = thumb.select_one("h3 a.movie-title")
        if a_tag and a_tag.get("href"):
            detail_urls.append(a_tag["href"])
        else:
            detail_urls.append(None)

    _prefetch_details([u for u in detail_urls if u])

    now = time.time()
    with _cache_lock:
        entries = [_detail_cache.get(u, {}) for u in detail_urls]
    tiers_by_thumb = [
        e.get("tiers", [])[:MAX_TIERS] if now < e.get("expires", 0) else []
        for e in entries
    ]
    magnets = [t["magnet"] for ts in tiers_by_thumb for t in ts if t.get("magnet")]
    started = time.monotonic()
    counts = get_counts(magnets)
    print(
        f"[scrape] counts for {len(counts)}/{len(magnets)} magnets "
        f"in {time.monotonic() - started:.2f}s",
        flush=True,
    )

    for i, thumb in enumerate(thumbs):
        detail_url = detail_urls[i]
        if not detail_url:
            continue
        a_tag = thumb.select_one("h3 a.movie-title")
        if not a_tag:
            continue
        raw_title = a_tag.get("title", "") or a_tag.get_text(strip=True)
        if not raw_title:
            continue

        tiers = tiers_by_thumb[i]

        if not tiers:
            base = english_title or raw_title
            parts = base.replace(":", "").replace("(", ".").replace(")", "").split(".")
            parts = [p.strip() for p in parts if p.strip()]
            enriched = ".".join(parts + ["Latino"])
            a_tag["title"] = enriched
            continue

        clones = []
        m = MOVIE_TITLE_YEAR_RE.match(raw_title.strip())
        year = m.group(2) if m else ""
        for tier in tiers:
            clone = copy.copy(thumb)
            clone_a = clone.select_one("h3 a.movie-title")
            if clone_a:
                if english_title and year:
                    enriched = build_enriched_title(
                        english_title + " (" + year + ")", tier
                    )
                else:
                    enriched = build_enriched_title(raw_title, tier)
                clone_a["title"] = enriched
                clone_a["data-size"] = tier.get("size", "")
                seeders, leechers = counts.get(tier.get("magnet"), FALLBACK_COUNTS)
                clone_a["data-seeders"] = str(seeders)
                clone_a["data-leechers"] = str(leechers)
                parsed = urlparse(detail_url)
                clone_a["href"] = (
                    parsed.path
                    + f"?_tier={tier.get('_heading_idx', 0)}"
                    + (("&" + parsed.query) if parsed.query else "")
                )
            clones.append(clone)

        parent = thumb.parent
        if parent:
            idx = list(parent.children).index(thumb)
            thumb.decompose()
            for j, clone in enumerate(clones):
                parent.insert(idx + j, clone)

    after = len(soup.select("#movies-block-main .movie-thumbnail"))
    print(f"[proxy] results: {before} → {after} (after enrichment)", flush=True)
    return str(soup)


def filter_detail_page(html_text, tier_index):
    soup = BeautifulSoup(html_text, "html.parser")
    headings = soup.select(".accordion__heading.accordion")
    if tier_index < 0 or tier_index >= len(headings):
        return html_text
    for i, heading in enumerate(headings):
        if i != tier_index:
            panel = heading.find_next_sibling("div", class_="panel")
            if panel:
                panel.decompose()
            heading.decompose()
    return str(soup)


def _is_listing_page(path, query_string):
    if path.rstrip("/") in ("peliculas", "series", "animes"):
        return True
    return "s=" in query_string


def rewrite_html(html_text, base_url):
    def replace_acortalink(m):
        encoded = m.group("encoded")
        try:
            real_url = decrypt_acortalink(encoded)
        except Exception:
            return m.group(0)
        return f"{m.group('prefix')}{m.group('quote')}{real_url}{m.group('quote')}"

    html_text = ACORTALINK_RE.sub(replace_acortalink, html_text)

    def rewrite_url(m):
        attr = m.group(1)
        url = m.group(2)

        if url.startswith("data:") or url.startswith("#"):
            return m.group(0)
        if "acortalink.net" in url:
            return m.group(0)

        parsed = urlparse(url)

        if parsed.netloc in SITE_HOSTS:
            new_url = base_url + (parsed.path or "/")
            if parsed.query:
                new_url += "?" + parsed.query
            return f"{attr}{new_url}"

        if url.startswith("/"):
            new_url = base_url + url
            return f"{attr}{new_url}"

        return m.group(0)

    html_text = ATTRIBUTE_URL_RE.sub(rewrite_url, html_text)

    return html_text


@app.route("/", defaults={"path": ""}, methods=["GET", "POST", "HEAD", "OPTIONS"])
@app.route("/<path:path>", methods=["GET", "POST", "HEAD", "OPTIONS"])
def proxy(path):
    _maybe_sweep_caches()
    base_url = request.host_url.rstrip("/")
    qs = request.query_string.decode("utf-8")
    parsed_qs = parse_qs(qs, keep_blank_values=True)
    tier_index = None
    if "_tier" in parsed_qs:
        raw_tier = parsed_qs.pop("_tier")[0]
        try:
            tier_index = int(raw_tier)
            if tier_index < 0:
                raise ValueError
        except (TypeError, ValueError):
            return Response("Invalid tier", status=400)

    english_title = ""
    if "s" in parsed_qs:
        original = parsed_qs["s"][0]
        post_type = parsed_qs.get("post_type", ["movies"])[0]
        clean = original.replace("+", " ")
        clean = re.sub(r"\s+\(?\d{4}\)?\s*$", "", clean)
        translated = translate_query(clean, post_type)
        if translated != clean:
            print(f"[tmdb] {original!r} → {translated!r}", flush=True)
            parsed_qs["s"] = [translated]
        english_title = get_english_title(clean, post_type)

    flat_qs = urlencode(parsed_qs, doseq=True) if parsed_qs else ""

    target_url = UPSTREAM.rstrip("/") + "/" + path
    if flat_qs:
        target_url += "?" + flat_qs

    headers = {
        k: v
        for k, v in request.headers
        if k.lower() not in ("host", "connection", "accept-encoding")
    }
    headers["Host"] = UPSTREAM_HOST
    headers["Accept-Encoding"] = "gzip, deflate"
    headers["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    )

    upstream_resp = requests.request(
        method=request.method,
        url=target_url,
        headers=headers,
        data=request.get_data() if request.method in ("POST",) else None,
        cookies=request.cookies,
        allow_redirects=False,
        timeout=UPSTREAM_TIMEOUT,
    )

    if upstream_resp.status_code in (301, 302, 303, 307, 308):
        location = upstream_resp.headers.get("Location", "")
        if location:
            parsed = urlparse(location)
            if parsed.netloc in SITE_HOSTS:
                location = base_url + (parsed.path or "/")
                if parsed.query:
                    location += "?" + parsed.query
            elif location.startswith("/"):
                location = base_url + location
        excluded = [
            "content-encoding",
            "content-length",
            "transfer-encoding",
            "connection",
        ]
        resp_headers = [
            (k, v)
            for k, v in upstream_resp.headers.items()
            if k.lower() not in excluded
        ]
        resp_headers.append(("Location", location))
        return Response(status=upstream_resp.status_code, headers=resp_headers)

    content_type = upstream_resp.headers.get("Content-Type", "").lower()
    excluded = ["content-encoding", "content-length", "transfer-encoding", "connection"]
    resp_headers = [
        (k, v) for k, v in upstream_resp.headers.items() if k.lower() not in excluded
    ]

    if upstream_resp.status_code >= 400:
        return Response(
            upstream_resp.content,
            status=upstream_resp.status_code,
            headers=resp_headers,
        )

    if "text/html" in content_type:
        html_text = upstream_resp.text
        if tier_index is not None:
            html_text = filter_detail_page(html_text, tier_index)
        elif _is_listing_page(path, qs):
            html_text = enrich_listing_page(html_text, english_title=english_title)
        html_text = rewrite_html(html_text, base_url)
        return Response(
            html_text, status=upstream_resp.status_code, headers=resp_headers
        )

    return Response(
        upstream_resp.content,
        status=upstream_resp.status_code,
        headers=resp_headers,
    )


if __name__ == "__main__":
    from waitress import serve

    if TMDB_API_KEY:
        print(
            (
                f"[tmdb] translation enabled (key=...{TMDB_API_KEY[-4:]}, "
                f"langs={TMDB_LANGUAGES})"
            ),
            flush=True,
        )
    else:
        print("[tmdb] translation DISABLED — set TMDB_API_KEY env var", flush=True)
    print(f"Proxy running on port 7070 -> {UPSTREAM}", flush=True)
    serve(app, host="0.0.0.0", port=7070)
