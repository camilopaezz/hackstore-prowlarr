# AGENTS.md

## Architecture

```
Prowlarr → Cardigann → hackstore.yml → proxy.py (localhost:7070) → hackstore.is
                                          ↓
                              decrypts acortalink URLs in HTML
                              rewrites href/src/action to proxy
                              enriches listing pages (pre-fetches movie
                                pages → clones results per quality tier)
                              filters detail pages to single quality tier
```

- `proxy.py` — Flask reverse proxy, must be running for the indexer to work
- `hackstore.yml` — Cardigann v11 indexer definition, installed into Prowlarr's `Definitions/Custom/`
- `decrypt_url.py` — called by the proxy to decrypt `acortalink.net/s.php?i=...` URLs into real magnet/torrent links

## Quality tier enrichment

The proxy clones each listing page result N times (once per quality tier found on the detail page), so Prowlarr sees separate results like:
- `Movie.2026.WEB-DL.4K.Latino`
- `Movie.2026.WEB-DL.1080p.Latino`
- `Movie.2026.1080p.Latino`
- `Movie.2026.720p.Latino`

Each clone's `href` includes `?_tier=N`. When Cardigann visits the detail page, the proxy serves it from the page cached while enriching and keeps only that quality's accordion section.

Only `/peliculas/` pages are pre-fetched: series and anime pages list episodes and have no downloads of their own.

## Search translation

- TMDB is asked for the title and the year Radarr sends, so remakes and sequels do not get mixed up.
- There is no fallback to `es` (Spain): the site uses Latin American titles, and Spain's differ (`Vaiana` for `Moana`).
- If no result is the wanted movie, the search is repeated once with the English title, and those results are used only if they contain it.
- Only results whose name matches the translated or English title get the English title. A trailing `: subtitle` is accepted only when the year matches. Labelling every result made Radarr see wrong movies as matches.

## Performance

- All upstream requests share one `requests.Session`, so its pooled connections skip the TLS handshake. Do not call `requests.get` directly.
- Detail pages are cached for `DETAIL_CACHE_TTL`, listings and searches for 5 minutes (`LISTING_CACHE_TTL`).
- HTML is parsed with `selectolax` (about 1 ms per detail page, against 50 ms with BeautifulSoup).

## Domain changes

The site changes domain now and then. The proxy then logs `moved to …` and results lose their tiers: update `UPSTREAM` in `proxy.py`.

## Env vars

| Var | Default | Description |
|---|---|---|
| `DETAIL_CACHE_TTL` | `3600` | Seconds to cache detail pages and their tiers |
| `MAX_TIERS` | `4` | Max quality tiers to expose per result |
| `TMDB_API_KEY` | `""` | TMDB API v3 key. If empty, query translation is skipped |
| `TMDB_LANGUAGE` | `es-MX` | Locale of the titles to search the site with |
| `TMDB_TITLE_CACHE_TTL` | `86400` | Seconds to cache translated titles |

## Commands

```bash
# Install deps
uv sync

# Start proxy (required before using the indexer in Prowlarr)
uv run proxy.py

# Test (tests/test_live_hackstore.py checks listing → tier → magnet on the real site)
uv run pytest

# Lint and format
uv run ruff check . && uv run ruff format .

# Validate YML against Prowlarr v11 schema
git clone https://github.com/Prowlarr/Indexers.git /tmp/prowlarr-indexers
cd /tmp/prowlarr-indexers && python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
python scripts/validate.py --single path/to/hackstore.yml definitions/v11/schema.json
```

## Docker / networking gotchas

When Prowlarr runs in Docker but the proxy runs on the host:

- **The proxy binds `0.0.0.0`**, not `127.0.0.1`. `localhost` inside Docker is the container's own loopback, not the host.
- **The proxy uses `request.host_url`** to determine the base URL for rewritten links — it automatically uses whatever host:port Prowlarr used to reach the proxy. No configuration needed.
- **`hackstore.yml` `links`** must match the URL Prowlarr can actually reach. Only keep the one Prowlarr can actually reach — remove `localhost` entries when using Docker.
- If you change the proxy host/port, update only `hackstore.yml` `links`.

## Schema gotchas

The v11 schema requires one of these in `search.fields` (even for indexers that extract downloads from detail pages):
- `download`, `magnet`, or `infohash` — use `text: "{{ .Result.details }}"` when the real download is extracted by the `download` block

Categories are handled by per-path `categories` arrays in `search.paths` — no `category` field in `search.fields` is needed when each path has its own category.

## Indexer gotchas

- **Title must include the year** (e.g. `Michael (2026)`) for Radarr/Sonarr to match results. Do not strip the year from the title field.
- **Download links are on detail pages**, not listing pages. The `download` field in `search.fields` points to `details`. The `download` block selectors run against the detail page HTML (after the proxy decrypts acortalink URLs).
- The first `table.newtab a.btn-slide` on any detail page is always the Bittorrent magnet link (highest quality).

## Install to Prowlarr

```bash
cp hackstore.yml <Prowlarr config>/Definitions/Custom/
# restart Prowlarr, then add indexer via UI
```

Common Prowlarr config paths:
- Docker: `/config/Definitions/Custom/`
- Linux: `~/.config/Prowlarr/Definitions/Custom/`
