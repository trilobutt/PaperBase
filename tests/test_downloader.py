"""PDF downloads end within a wall-clock deadline, however the server paces its bytes."""
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from paperbase.core import downloader


class _Trickle(httpx.AsyncByteStream):
    """A body that never ends, one byte at a time, each well inside any read timeout."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.05)
            yield b"%"


def _client(stream: httpx.AsyncByteStream) -> httpx.AsyncClient:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/pdf"},
                              stream=stream)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_trickling_download_is_abandoned_at_the_deadline(tmp_path: Path,
                                                         monkeypatch) -> None:
    monkeypatch.setattr(downloader, "_DOWNLOAD_DEADLINE", 0.5)

    async def run() -> downloader.DownloadResult:
        async with _client(_Trickle()) as client:
            return await downloader.download_pdf_direct(
                "https://example.org/slow.pdf", "10.1/slow", tmp_path, client)

    result = asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert not result.success
    assert result.reason == "http_error"
    assert list(tmp_path.iterdir()) == []


def test_prompt_download_succeeds(tmp_path: Path) -> None:
    body = b"%PDF-1.4 fake"

    async def run() -> downloader.DownloadResult:
        async with _client(httpx.ByteStream(body)) as client:
            return await downloader.download_pdf_direct(
                "https://example.org/fast.pdf", "10.1/fast", tmp_path, client)

    result = asyncio.run(run())
    assert result.success
    assert result.tmp_path is not None and result.tmp_path.read_bytes() == body
