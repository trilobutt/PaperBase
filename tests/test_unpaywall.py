import asyncio
from pathlib import Path

import httpx

from paperbase.core.downloader import download_pdf_direct, download_via_unpaywall
from paperbase.core.metadata import RateLimiter


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_unpaywall_refusal_is_reported_as_rate_limited(tmp_path: Path) -> None:
    async def go() -> str:
        async with _client(lambda _req: httpx.Response(429)) as client:
            limiter = RateLimiter()
            result = await download_via_unpaywall("10.1/x", "a@b.c", tmp_path, limiter, client)
            assert limiter.unpaywall_calls == 1
            return result.reason

    assert asyncio.run(go()) == "rate_limited"


def test_unpaywall_landing_page_is_searched_for_its_pdf(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.unpaywall.org":
            best = {"url": "https://j.org/article", "url_for_pdf": None}
            return httpx.Response(200, json={"best_oa_location": best, "oa_locations": [best]})
        if req.url.path == "/article":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                '<html><head><meta name="citation_pdf_url" content="https://j.org/a.pdf">'
                "</head></html>"))
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")

    async def go() -> bytes:
        async with _client(handler) as client:
            result = await download_via_unpaywall(
                "10.1/x", "a@b.c", tmp_path, RateLimiter(), client)
        assert result.tmp_path is not None
        return result.tmp_path.read_bytes()

    assert asyncio.run(go()) == b"%PDF"


def test_concurrent_downloads_without_doi_get_their_own_files(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/pdf"},
                              content=req.url.path.encode())

    async def go() -> list[bytes]:
        async with _client(handler) as client:
            results = await asyncio.gather(
                *(download_pdf_direct(f"https://x.org/{i}", None, tmp_path, client)
                  for i in range(4))
            )
        return [r.tmp_path.read_bytes() for r in results if r.tmp_path]

    assert sorted(asyncio.run(go())) == [b"/0", b"/1", b"/2", b"/3"]
