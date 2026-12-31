# hackstore-prowlarr

Prowlarr indexer proxy for [hackstore.is](https://hackstore.is) — provides Latin-American Spanish movies, series, and anime to Radarr/Sonarr.

## Features

- **Reverse proxy** — proxies hackstore.is, rewriting all links so Prowlarr stays within the proxy
- **acortalink decryption** — decrypts `acortalink.net/s.php?i=…` URLs into real magnet/torrent links
- **Quality tier enrichment** — listing pages are automatically cloned per quality tier (2160p, 1080p, 720p, etc.) with metadata like size and source
- **Real seeder counts** — asks each torrent's trackers for seeders and leechers, and reports 1 of each when no tracker knows it
- **TMDB query translation** (optional) — translates English search queries to Latin-American Spanish via TMDB API for better search results

## Quick start (Docker)

```bash
docker run -d \
  -p 7070:7070 \
  -e TMDB_API_KEY=your_tmdb_api_key \
  ghcr.io/camilopaezz/hackstore-prowlarr:latest
```

CI publishes `latest` from `main`, plus `pr-<number>` and commit SHA tags. To build it yourself: `docker build -t hackstore-proxy .`

**Important:** you must edit `hackstore.yml` `links` to point to the proxy URL Prowlarr can reach — e.g. `http://<your-host-ip>:7070/`. Then install the YML into Prowlarr's `Definitions/Custom/`.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `UPSTREAM_URL` | `https://hackstore.is` | Site to proxy; change it if hackstore moves domain again |
| `DETAIL_CACHE_TTL` | `3600` | Seconds to cache detail pages and their tiers |
| `MAX_TIERS` | `4` | Max quality tiers to expose per listing result |
| `SCRAPE_TIMEOUT` | `2` | Max seconds a search waits for trackers to report seeder counts |
| `SCRAPE_CACHE_TTL` | `1800` | Seconds to cache seeder/leecher counts |
| `TMDB_API_KEY` | `""` | TMDB API v3 key. If empty, query translation is skipped |
| `TMDB_LANGUAGE` | `es-MX` | Locale of the titles to search the site with |
| `TMDB_TITLE_CACHE_TTL` | `86400` | Seconds to cache translated titles |

If the site moves to another domain, the proxy logs `moved to …`: set `UPSTREAM_URL`.

## Architecture

```
Prowlarr → Cardigann → hackstore.yml → proxy.py (localhost:7070) → hackstore.is
                                          ↓
                              decrypts acortalink URLs in HTML
                              rewrites href/src/action to proxy
                              enriches listing pages (pre-fetches movie
                                pages → clones results per quality tier)
                              filters detail pages to single quality tier
                              asks UDP trackers for seeder/leecher counts
```

## Setup with Prowlarr

1. Copy `hackstore.yml` to `<Prowlarr config>/Definitions/Custom/`
2. Edit the `links` section in `hackstore.yml` to match your proxy URL (remove the LAN IP entries, add your own)
3. Restart Prowlarr
4. Settings → Indexers → Add → search "Hackstore" → add it

Common Prowlarr config paths:
- Docker: `/config/Definitions/Custom/`
- Linux: `~/.config/Prowlarr/Definitions/Custom/`

## Docker networking

When Prowlarr runs in Docker but the proxy runs on the host:
- The proxy binds `0.0.0.0` automatically
- The proxy uses `request.host_url` to determine the base URL for rewritten links — no configuration needed
- Ensure `hackstore.yml` links match the URL Prowlarr can reach the proxy at

## Development

```bash
# Install deps
uv sync

# Start proxy
uv run proxy.py

# Lint & format
uv run ruff check .          # check only
uv run ruff check . --fix    # auto-fix
uv run ruff format .         # format code

# Test (tests/test_live_hackstore.py needs network access)
uv run pytest
```
