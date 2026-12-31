import json

import pytest
import requests
from selectolax.lexbor import LexborHTMLParser

import proxy

DETAIL = """
<div class="accordion__heading accordion">Ver WEB-DL 2160p Latino AAC 5.1</div>
<div class="panel"><table><tr><td class="fuente-td">8 GB</td></tr></table></div>
<div class="accordion__heading accordion">Ver WEB-DL 4k Latino AAC 5.1</div>
<div class="panel"><table><tr><td class="fuente-td">9 GB</td></tr></table></div>
<div class="accordion__heading accordion">Ver WEB-DL 2160p Latino AC3 5.1</div>
<div class="accordion__heading accordion">Ver 720p latino - ingles</div>
<div class="panel"><table><tr><td class="fuente-td">800 MB</td></tr></table></div>
"""
TIERS = [
    proxy.Tier(0, "WEB-DL", "2160p", "8 GB", ""),
    proxy.Tier(2, "WEB-DL", "2160p", "", ""),
    proxy.Tier(3, "", "720p", "800 MB", ""),
]

UNA = proxy.Titles("Una pelicula", "Movie: One", "2026")


def listing(*results):
    cards = "".join(
        f'<div class="movie-thumbnail"><h3><a class="movie-title" '
        f'href="{proxy.UPSTREAM}/{path}" title="{title}">{title}</a></h3></div>'
        for path, title in results
    )
    return f'<div id="movies-block-main">{cards}</div>'


def results(html):
    links = LexborHTMLParser(html).css("#movies-block-main .movie-thumbnail h3 a")
    return [(a.attrs["title"], a.attrs["href"]) for a in links]


@pytest.fixture
def upstream(monkeypatch):
    """Serve canned pages by URL and record the requests made."""

    class Upstream:
        pages = {}
        calls = []

        def get(self, url, params=None, timeout=None):
            self.calls.append((url, dict(params or {})))
            resp = requests.Response()
            resp.url = requests.Request("GET", url, params=params).prepare().url
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
            resp.encoding = "utf-8"
            page = self.pages.get(url.removeprefix(f"{proxy.UPSTREAM}/"))
            resp.status_code = 404 if page is None else 200
            resp._content = (page or "").encode()
            return resp

    fake = Upstream()
    fake.pages, fake.calls = {}, []
    monkeypatch.setattr(proxy.session, "get", fake.get)
    for func in (proxy.fetch_listing, proxy.fetch_detail, proxy.tmdb_titles):
        func.cache.clear()
    return fake


@pytest.fixture
def client():
    return proxy.app.test_client()


def test_extract_tiers_deduplicates_by_source_quality_and_audio():
    assert proxy.extract_tiers(DETAIL) == TIERS


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ("Movie: Name (2026)", None, "WEB-DL", "2160p"),
            "Movie Name.2026.WEB-DL.2160p",
        ),
        (("Movie Name (2026)",), "Movie Name.2026"),
        (("Una Película (1994)", UNA), "Movie One.1994"),
        (("Una pelicula: Subtítulo (2026)", UNA), "Movie One.2026"),
        (("Movie: One: Subtítulo (2026)", UNA), "Movie One.2026"),
        (("Una pelicula: Otra (1994)", UNA), "Una pelicula Otra.1994"),
        (("Una pelicula 2 (2026)", UNA), "Una pelicula 2.2026"),
        (("Otra Una Pelicula (2026)", UNA), "Otra Una Pelicula.2026"),
        (("Avengers Endgame: Encore ()",), "Avengers Endgame Encore"),
        (("Breaking Bad",), "Breaking Bad"),
        (("Movie\nName (2026)",), "Movie Name.2026"),
        (("Una Pelicula (2001) EXTENDED CUT", UNA), "Movie One.2001.EXTENDED CUT"),
    ],
)
def test_build_title(args, expected):
    assert proxy.build_title(*args) == f"{expected}.Latino"


@pytest.mark.parametrize("index", range(4))
def test_filter_detail_keeps_only_the_selected_tier(index):
    html = proxy.filter_detail(DETAIL, index)

    sizes = ("8 GB", "9 GB", None, "800 MB")
    assert html.count("accordion__heading") == 1
    assert [s for s in sizes if s and s in html] == [s for s in [sizes[index]] if s]


def test_filter_detail_leaves_page_alone_when_tier_is_gone():
    assert proxy.filter_detail(DETAIL, 9).count("accordion__heading") == 4


def test_rewrite_html(monkeypatch):
    monkeypatch.setattr(
        proxy, "decrypt_acortalink", lambda encoded: f"magnet:{encoded}"
    )

    html = proxy.rewrite_html(
        '<a href="https://acortalink.net/s.php?i=abc">dl</a>'
        '<a href="https:///s.php?i=def">link without a host</a>'
        f'<img src="{proxy.UPSTREAM}/media/x.png">'
        '<a href="https://www.hackstore.fo/series/old/">old domain</a>',
        "http://proxy.local:7070",
    )

    assert 'href="magnet:abc"' in html
    assert 'href="magnet:def"' in html
    assert 'href="http://proxy.local:7070/series/old/"' in html
    assert 'src="http://proxy.local:7070/media/x.png"' in html


def test_rewrite_html_keeps_links_that_fail_to_decrypt():
    html = '<a href="https://acortalink.net/s.php?i=broken">dl</a>'

    assert proxy.rewrite_html(html, "http://proxy.local") == html


def test_listing_is_split_per_tier_and_grab_reuses_the_cached_page(upstream, client):
    # The site percent-encodes in lowercase; the grab must still hit the cache.
    upstream.pages["peliculas/"] = listing(
        ("peliculas/%ed%81%ac-2026/", "Movie (2026)"),
        ("peliculas/broken-2025/", "Broken (2025)"),
        ("series/show-2024/", "Show (2024)"),
    )
    upstream.pages["peliculas/\ud06c-2026/"] = DETAIL

    found = results(client.get("/peliculas/").text)

    url = "http://localhost/peliculas/%ed%81%ac-2026/?_tier="
    assert found == [
        ("Movie.2026.WEB-DL.2160p.Latino", f"{url}0"),
        ("Movie.2026.WEB-DL.2160p.Latino", f"{url}2"),
        ("Movie.2026.720p.Latino", f"{url}3"),
        ("Broken.2025.Latino", "http://localhost/peliculas/broken-2025/"),
        ("Show.2024.Latino", "http://localhost/series/show-2024/"),
    ]
    assert not [url for url, _ in upstream.calls if "/series/" in url]

    before = len(upstream.calls)
    grab = client.get(found[2][1])
    assert "800 MB" in grab.text and "8 GB" not in grab.text
    assert len(upstream.calls) == before


def test_tier_magnet_is_the_first_link_only_when_it_is_a_magnet(monkeypatch):
    monkeypatch.setattr(
        proxy, "decrypt_acortalink", lambda encoded: f"magnet:{encoded}"
    )
    html = "".join(
        f'<div class="accordion__heading accordion">{quality}</div><div class="panel">'
        f'<table class="newtab"><tr><td><a class="btn-slide" href="{first}"></a></td>'
        '<td><a class="btn-slide" href="magnet:second"></a></td></tr></table></div>'
        for quality, first in (
            ("1080p", "https://acortalink.net/s.php?i=abc"),
            ("720p", "https://mega.nz/file/x"),
            ("2160p", "https:///s.php?i=def"),
        )
    )

    magnets = [tier.magnet for tier in proxy.extract_tiers(html)]
    assert magnets == ["magnet:abc", "", "magnet:def"]


def test_listing_exposes_seeder_counts_and_falls_back(monkeypatch):
    magnets = ("magnet:a", "magnet:b", "magnet:c", "")
    tiers = [proxy.Tier(i, "", "1080p", "", m) for i, m in enumerate(magnets)]
    monkeypatch.setattr(proxy, "result_tiers", lambda path: tiers)
    monkeypatch.setattr(
        proxy, "get_counts", lambda magnets: {"magnet:a": (39, 28), "magnet:b": (0, 2)}
    )

    html = proxy.enrich_listing(listing(("peliculas/movie/", "Movie (2026)")))

    links = LexborHTMLParser(html).css("a.movie-title")
    assert [(a.attrs["data-seeders"], a.attrs["data-leechers"]) for a in links] == [
        ("39", "28"),
        ("0", "2"),
        ("1", "1"),
        ("1", "1"),
    ]


@pytest.mark.parametrize(
    "site", ["", "//hackstore.is", "HTTPS://www.hackstore.fo", proxy.UPSTREAM]
)
def test_every_form_of_site_link_is_recognised(monkeypatch, site):
    paths = []
    monkeypatch.setattr(proxy, "result_tiers", lambda path: paths.append(path) or [])
    page = listing(("peliculas/a/", "A (2026)")).replace(proxy.UPSTREAM, site)

    proxy.enrich_listing(page)

    assert paths == ["peliculas/a/"]
    if site:
        html = f'<a href="{site}">home</a><a href="{site}/b">b</a>'
        expected = '<a href="http://p/">home</a><a href="http://p/b">b</a>'
        assert proxy.rewrite_html(html, "http://p") == expected


def test_max_tiers_limits_results(upstream, client, monkeypatch):
    monkeypatch.setattr(proxy, "MAX_TIERS", 1)
    upstream.pages["peliculas/"] = listing(("peliculas/movie/", "Movie (2026)"))
    upstream.pages["peliculas/movie/"] = DETAIL

    assert len(results(client.get("/peliculas/").text)) == 1


@pytest.mark.parametrize("tier", ["bad", "-1", ""])
def test_invalid_tier_is_rejected_before_upstream(upstream, client, tier):
    response = client.get(f"/peliculas/example/?_tier={tier}")

    assert (response.status_code, response.text) == (400, "Invalid tier")
    assert upstream.calls == []


def test_upstream_errors_keep_their_status(upstream, client):
    assert client.get("/peliculas/gone/?_tier=0").status_code == 404
    assert client.get("/peliculas/").status_code == 404


def test_search_is_translated_and_results_get_the_english_title(
    upstream, client, monkeypatch
):
    monkeypatch.setattr(proxy, "TMDB_API_KEY", "key")
    tmdb = "https://api.themoviedb.org/3"
    upstream.pages |= {
        f"{tmdb}/search/movie": json.dumps({"results": [{"id": 1, "title": "Movie"}]}),
        f"{tmdb}/movie/1": json.dumps({"title": "Pelicula"}),
        "": listing(
            ("peliculas/pelicula/", "Pelicula (2026)"),
            ("peliculas/otra/", "Otra Pelicula (2026)"),
        ),
    }

    # Prowlarr sends the "+" from keywordsfilters either encoded or as a space.
    for query in ("movie%2B2026", "movie+2026"):
        found = results(client.get(f"/?s={query}&post_type=movies").text)
        assert [title for title, _ in found] == [
            "Movie.2026.Latino",
            "Otra Pelicula.2026.Latino",
        ]

    searches = [params for url, params in upstream.calls if url == f"{proxy.UPSTREAM}/"]
    assert searches == [{"s": "Pelicula", "post_type": "movies"}]
    lookups = [params for url, params in upstream.calls if url.startswith(tmdb)]
    assert [(p.get("primary_release_year"), p.get("language")) for p in lookups] == [
        ("2026", None),
        (None, "es-MX"),
    ]


@pytest.mark.parametrize(
    ("localized", "english", "expected", "searches"),
    [
        # Found under the localized title: no second search.
        ("Una Pelicula (2026)", "Movie: One (2026)", "Una Pelicula (2026)", 1),
        ("Una Pelicula (1994)", "Movie: One (2026)", "Movie: One (2026)", 2),
        ("Otra (2026)", "Nada (2026)", "Otra (2026)", 2),
        ("Otra (2026)", None, "Otra (2026)", 2),
    ],
)
def test_search_falls_back_to_english(
    monkeypatch, localized, english, expected, searches
):
    pages = {UNA.localized: localized, UNA.english: english}
    calls = []

    def fetch_listing(path, params):
        calls.append(params)
        title = pages[dict(params)["s"]]
        if title is None:
            raise requests.ConnectionError
        return listing(("peliculas/x/", title))

    monkeypatch.setattr(proxy, "fetch_listing", fetch_listing)

    html = proxy.search_listing("", {"s": UNA.localized}, UNA)

    assert html == listing(("peliculas/x/", expected))
    assert len(calls) == searches


def test_search_without_tmdb_match_is_left_alone(upstream, monkeypatch):
    monkeypatch.setattr(proxy, "TMDB_API_KEY", "key")
    upstream.pages["https://api.themoviedb.org/3/search/movie"] = '{"results": []}'
    params = {"s": "Blade Runner 2049"}

    assert proxy.translate_search(params) == (params, None)


@pytest.mark.parametrize(
    "body",
    [
        "{}",
        "[]",
        "oops",
        '{"results": [{"id": 1}]}',
        '{"results": [{"id": 1, "title": null}]}',
    ],
)
def test_unexpected_tmdb_data_leaves_the_search_alone(upstream, monkeypatch, body):
    monkeypatch.setattr(proxy, "TMDB_API_KEY", "key")
    upstream.pages["https://api.themoviedb.org/3/search/movie"] = body
    upstream.pages["https://api.themoviedb.org/3/movie/1"] = '{"title": "Pelicula"}'
    params = {"s": "movie 2026"}

    assert proxy.translate_search(params) == (params, None)


def test_result_without_title_does_not_break_the_listing():
    html = listing(("series/a/", "A (2026)")).replace('title="A (2026)"', "title")

    assert results(proxy.enrich_listing(html)) == [
        ("Latino", f"{proxy.UPSTREAM}/series/a/")
    ]


def test_tmdb_failure_falls_back_to_the_original_query(upstream, monkeypatch, caplog):
    monkeypatch.setattr(proxy, "TMDB_API_KEY", "secret-key")
    params = {"s": "movie", "post_type": "animes"}

    assert proxy.translate_search(params) == (params, None)
    assert "secret-key" not in caplog.text
