import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

from paperbase.core.metadata import RateLimiter
from paperbase.core.scraper import scrape_landing_page

logger = logging.getLogger(__name__)

# Per kind of location (PDF link, landing page): bounds the requests one DOI can cost.
_MAX_TRIES = 3

# Wall-clock bound on one PDF download, headers to last byte. httpx's timeout applies to
# each read separately, so a server sending a few bytes every minute never trips it: one
# such server held an alert-import chunk open for over an hour with nothing written.
# 300s still allows a 30 MB PDF at 100 KB/s.
_DOWNLOAD_DEADLINE = 300.0

UNPAYWALL_BASE = "https://api.unpaywall.org/v2"
_BROWSER_UA = "Mozilla/5.0 (compatible; PaperBase/1.0)"


def _sanitise_doi_for_path(doi: str) -> str:
    """Make a DOI filesystem-safe."""
    return re.sub(r"[/\\:*?\"<>|]", "_", doi)


@dataclass
class DownloadResult:
    success: bool
    tmp_path: Optional[Path] = None
    reason: str = ""        # "no_oa_pdf" | "not_pdf" | "http_error" | ""


async def download_via_unpaywall(
    doi: str,
    user_email: str,
    tmp_dir: Path,
    rate_limiter: RateLimiter,
    client: httpx.AsyncClient,
) -> DownloadResult:
    """Look up Unpaywall and download the best OA PDF for a DOI."""
    await rate_limiter.acquire_unpaywall()

    url = f"{UNPAYWALL_BASE}/{doi}"
    try:
        resp = await client.get(url, params={"email": user_email}, follow_redirects=True,
                                timeout=30.0)
    except httpx.HTTPError as e:
        logger.warning("Unpaywall request failed for %s: %s", doi, e)
        return DownloadResult(success=False, reason="http_error")

    # 429 is Unpaywall refusing the caller, and 5xx is Unpaywall failing: neither says
    # anything about the paper, so neither may be reported as "no open-access copy".
    if resp.status_code == 429:
        logger.warning("Unpaywall rate limit hit at %s", doi)
        return DownloadResult(success=False, reason="rate_limited")
    if resp.status_code >= 500:
        logger.warning("Unpaywall returned %d for %s", resp.status_code, doi)
        return DownloadResult(success=False, reason="http_error")
    if resp.status_code != 200:
        logger.debug("Unpaywall returned %d for %s", resp.status_code, doi)
        return DownloadResult(success=False, reason="no_oa_pdf")

    data = resp.json()
    best = data.get("best_oa_location")
    if not best:
        return DownloadResult(success=False, reason="no_oa_pdf")

    # Every open copy, best first. The best location's PDF link is often a publisher that
    # refuses scripted downloads while a repository copy downloads fine, and many open
    # papers (PLOS, BMC) are listed with a landing page and no PDF link at all.
    locations = [best] + [loc for loc in data.get("oa_locations") or [] if loc != best]
    pdf_urls = list(dict.fromkeys(loc["url_for_pdf"] for loc in locations
                                  if loc.get("url_for_pdf")))
    landing_urls = list(dict.fromkeys(loc["url"] for loc in locations
                                      if loc.get("url") and loc["url"] not in pdf_urls))

    last = DownloadResult(success=False, reason="no_oa_pdf")
    for pdf_url in pdf_urls[:_MAX_TRIES]:
        last = await _download_pdf(pdf_url, doi, tmp_dir, client)
        if last.success:
            return last
    for landing_url in landing_urls[:_MAX_TRIES]:
        # The landing page may itself serve the PDF; otherwise its citation_pdf_url
        # (or the scraper's other cues) names it.
        try:
            scrape = await scrape_landing_page(landing_url, client)
            pdf_url = scrape.pdf_url
        except ValueError as e:
            if str(e) != "direct_pdf":
                continue
            pdf_url = landing_url
        if not pdf_url or pdf_url in pdf_urls:
            continue
        last = await _download_pdf(pdf_url, doi, tmp_dir, client)
        if last.success:
            return last
    return last


async def download_pdf_direct(
    url: str, doi: Optional[str], tmp_dir: Path, client: httpx.AsyncClient
) -> DownloadResult:
    """Download a PDF directly from a URL."""
    label = doi or "unknown"
    return await _download_pdf(url, label, tmp_dir, client)


async def _download_pdf(
    url: str, label: str, tmp_dir: Path, client: httpx.AsyncClient
) -> DownloadResult:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitise_doi_for_path(label)
    # Unique per download: the importer runs several downloads at once, and every URL
    # without a DOI carries the label "unknown", so a shared name let two downloads write
    # into one file and file one paper's bytes under another's metadata.
    tmp_path = tmp_dir / f"{safe_name}_{uuid.uuid4().hex[:12]}.pdf"

    try:
        async with asyncio.timeout(_DOWNLOAD_DEADLINE):
            async with client.stream(
                "GET", url, follow_redirects=True, timeout=60.0,
                headers={"User-Agent": _BROWSER_UA},
            ) as resp:
                if resp.status_code not in (200, 206):
                    return DownloadResult(success=False, reason="http_error")
                ct = resp.headers.get("content-type", "")
                if not ct.startswith("application/pdf"):
                    return DownloadResult(success=False, reason="not_pdf")
                with open(tmp_path, "wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        fh.write(chunk)
    except httpx.HTTPError as e:
        logger.warning("PDF download failed for %s: %s", label, e)
        tmp_path.unlink(missing_ok=True)
        return DownloadResult(success=False, reason="http_error")
    except TimeoutError:
        logger.warning("PDF download for %s passed %.0fs; abandoned", label,
                       _DOWNLOAD_DEADLINE)
        tmp_path.unlink(missing_ok=True)
        return DownloadResult(success=False, reason="http_error")

    return DownloadResult(success=True, tmp_path=tmp_path)
