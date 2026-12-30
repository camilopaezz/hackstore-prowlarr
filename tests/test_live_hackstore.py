"""End-to-end check against the real site; needs network access."""

from selectolax.lexbor import LexborHTMLParser

from proxy import app


def test_listing_and_grab_e2e():
    client = app.test_client()

    listing = client.get("/peliculas/")
    assert listing.status_code == 200
    link = LexborHTMLParser(listing.text).css_first(
        '#movies-block-main .movie-thumbnail h3 a.movie-title[href*="_tier="]'
    )
    assert link is not None
    assert link.attrs["href"].startswith("http://localhost/")

    detail = client.get(link.attrs["href"])
    assert detail.status_code == 200
    page = LexborHTMLParser(detail.text)
    assert len(page.css(".accordion__heading.accordion")) == 1
    download = page.css_first("table.newtab a.btn-slide")
    assert download.attrs["href"].startswith("magnet:")
