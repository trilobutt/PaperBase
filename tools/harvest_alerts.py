"""Harvest citing papers from citation-alert emails into PaperBase import lists.

Reads a Thunderbird mbox (never writes to it), records every citing paper in
`<out>/harvest.db`, and writes `dois_NNN.txt` / `urls_NNN.txt` batches for the
Import dialog, skipping papers the library already holds.

    py -3.12 tools/harvest_alerts.py --mbox "<profile>/Alerts" --out alert_harvest

The `papers` table accumulates across runs and is never emptied: once the source
mail is deleted it is the only record. The `messages` table describes the latest
run, giving how many papers each email yielded.
"""

import argparse
import email
import email.message
import email.utils
import html
import logging
import os
import re
import sqlite3
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

SCHOLAR = "scholaralerts-noreply@google.com"
# Senders using the publisher "article event alert" family of templates.
PUBLISHERS = frozenset({
    "announce@annualreviews.org",
    "aaas@alerts.sciencepubs.org",
    "wileyonlinelibrary@wiley.com",
    "no-reply@pnas.nas.edu",
    "alerts@royalsocietypublishing.org",
    "noreply@press.uchicago.edu",
    "noreply@scup.com",
    "donotreply@idunn.no",
    "alerts@tandfonline.com",
    "helpdesk@bioone.org",
    "donotreply@elsevierhealth.com",
})
# HighWire CiteTrack sends from one mailbox per journal.
HIGHWIRE_DOMAINS = ("@alerts.highwire.org", "@aaas-alerts.org")

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s?&#\"'<>]+")
TEXT_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]*[^\s\"<>.,;:)\]]")
VIEW_SUFFIX_RE = re.compile(
    r"(?:/(?:full|abstract|pdf|epub|meta|fulltext|html)|\.pdf|\.full|\.abstract|\.xml|\.html)+/?$"
)
# Path segments that follow a DOI on OJS and Frontiers-style sites.
VIEW_TAIL_RE = re.compile(r"/(?:full|galley|download)(?:/.*)?$")
PREPRINT_PREFIXES = ("10.1101/", "10.64898/")
PREPRINT_VERSION_RE = re.compile(r"v\d+$")
# Silverchair hosts append a numeric article id (and title slug) after the DOI. Elsewhere
# a trailing run of digits is part of the DOI itself (SAGE, IOP).
# An id followed by a slug is unambiguous on any host.
ID_AND_SLUG_RE = re.compile(r"/\d{5,}/[^/]+$")
SILVERCHAIR_HOSTS = (
    "academic.oup.com", "royalsocietypublishing.org", "journals.biologists.com",
    "pubs.geoscienceworld.org", "rupress.org", "direct.mit.edu", "portlandpress.com",
    "ashpublications.org", "read.dukeupress.edu",
)
# Taylor & Francis and Nomos append a title slug to the DOI.
SLUGGED_PREFIXES = ("10.4324/", "10.1201/", "10.5771/")
ARTICLE_ID_RE = re.compile(r"/\d{5,}(?:/[^/]*)?$")
HEADING_RE = re.compile(r"(?is)<h3[^>]*>((?:(?!</h3>).)*)</h3>")
ANCHOR_RE = re.compile(r"(?is)<a\s[^>]*?href\s*=\s*\"([^\"]+)\"[^>]*>(.*?)</a>")
TAG_RE = re.compile(r"<[^>]+>")
CITING_RE = re.compile(
    r"(?i)following\s+citing\s+publication|citing\s+literature|cited\s+by\s+the\s+following"
    r"|has\s+been\s+cited\s+in|>\s*Results?:"
)
FOOTER_RE = re.compile(
    r"(?i)to\s+manage\s+your|you\s+are\s+receiving\s+this\s+content|this\s+message\s+was\s+sent"
    r"|to\s+update\s+which\s+email|this\s+email\s+is\s+sent\s+on\s+behalf|READERS\s+SERVICES"
    r"|class=\"es-footer|You\s+should\s+carry\s+out"
)

# Query parameters that identify a reader or a campaign rather than a document.
TRACKING_PARAMS = frozenset({
    "casa_token", "ct", "sa_campaign", "_sg", "_sg%5b0%5d", "_sg[0]", "_tp", "via",
    "dgcid", "fbclid", "gclid", "nosfx", "origin", "rss", "pq-origsite",
})
# Click-counting redirect links used by publisher mailers.
REDIRECTOR_RE = re.compile(r"(?i)^https?://[^/]+/(?:ls|wf)/click\b")
USER_AGENT = "Mozilla/5.0 (compatible; PaperBase/1.0)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT NOT NULL,
    sender     TEXT NOT NULL,
    papers     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS papers (
    key    TEXT PRIMARY KEY,
    doi    TEXT,
    url    TEXT,
    title  TEXT NOT NULL,
    norm   TEXT NOT NULL,
    sender TEXT NOT NULL,
    seen   TEXT NOT NULL
);
"""


@dataclass(slots=True, frozen=True)
class Hit:
    """One citing paper found in one email."""

    title: str
    url: str | None
    doi: str | None


def norm(title: str) -> str:
    folded = unicodedata.normalize("NFKD", title).casefold()
    return "".join(c for c in folded if c.isalnum())


def clean(fragment: str) -> str:
    return " ".join(html.unescape(TAG_RE.sub(" ", fragment)).split())


def clean_url(url: str) -> str:
    """Drop tracking parameters and fragments, leaving the document's own address."""
    parts = urllib.parse.urlsplit(url.strip())
    kept = [
        pair for pair in parts.query.lstrip("?").split("&")
        if pair
        and (not parts.netloc.startswith("books.google.") or pair.split("=", 1)[0] == "id")
        and not pair.lower().startswith("utm_")
        and pair.split("=", 1)[0].lower() not in TRACKING_PARAMS
    ]
    return urllib.parse.urlunsplit(parts._replace(query="&".join(kept), fragment=""))


def url_doi(url: str) -> str | None:
    """Return the Crossref DOI a URL carries or implies, lower-cased."""
    plain = urllib.parse.unquote(url)
    if match := DOI_RE.search(plain):
        doi = match.group(0).rstrip("./;,)")
        doi = VIEW_SUFFIX_RE.sub("", VIEW_TAIL_RE.sub("", doi))
        doi = ID_AND_SLUG_RE.sub("", doi)
        if urllib.parse.urlsplit(url).netloc.endswith(SILVERCHAIR_HOSTS):
            doi = VIEW_SUFFIX_RE.sub("", ARTICLE_ID_RE.sub("", doi))
        if doi.startswith(SLUGGED_PREFIXES):
            doi = "/".join(doi.split("/")[:2])
        if doi.startswith(PREPRINT_PREFIXES):
            doi = PREPRINT_VERSION_RE.sub("", VIEW_SUFFIX_RE.sub("", doi))
        return doi.lower() if "/" in doi else None
    # bioRxiv and medRxiv PDF paths carry the identifier but not the registrant, which
    # moved from 10.1101 to 10.64898 in December 2025.
    if match := re.search(
        r"(?:bio|med)rxiv\.org/content/(?:bio|med)rxiv/early/(\d{4})/(\d\d)/\d\d/"
        r"(\d{4}\.\d\d\.\d\d\.\d+|\d{5,})",
        plain,
    ):
        year, month, ident = match.groups()
        prefix = "10.64898/" if (year, month) >= ("2025", "12") else "10.1101/"
        return prefix + ident
    for pattern, prefix in (
        (r"nature\.com/articles/([A-Za-z0-9.\-_]+?)(?:\.pdf)?(?:[?#]|$)", "10.1038/"),
        (r"peerj\.com/articles/(\d+)", "10.7717/peerj."),
        (r"elifesciences\.org/(?:articles|reviewed-preprints)/(\d+)", "10.7554/elife."),
        (r"biorxiv\.org/cgi/\S*?/(\d{4}\.\d\d\.\d\d\.\d+)", "10.1101/"),
    ):
        if match := re.search(pattern, plain):
            return (prefix + match.group(1)).lower()
    return None


def make_hit(title: str, url: str | None) -> Hit:
    if url:
        # arXiv DOIs are DataCite, which Unpaywall does not index: hand over the PDF.
        if match := re.search(r"arxiv\.org/(?:abs|pdf)/([\w.\-/]+?)(?:\.pdf)?(?:[?#]|$)", url):
            return Hit(title, "https://arxiv.org/pdf/" + match.group(1), None)
        parts = urllib.parse.urlsplit(url)
        # A link back into Scholar itself leads to no document.
        if parts.scheme not in ("http", "https") or parts.netloc == "scholar.google.com":
            url = None
    if url and not REDIRECTOR_RE.match(url):
        url = clean_url(url)
        return Hit(title, url, url_doi(url))
    return Hit(title, url, None)


def scholar_hits(body: str) -> list[Hit]:
    hits = []
    for inner in HEADING_RE.findall(body):
        anchor = ANCHOR_RE.search(inner)
        if anchor:
            href = html.unescape(anchor.group(1))
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
            target = query["url"][0] if "scholar_url" in href and "url" in query else href
            title = clean(anchor.group(2))
        else:
            target = None
            title = re.sub(r"^(?:\[\w+\]\s*)+", "", clean(inner))
        if title:
            hits.append(make_hit(title, target))
    return hits


def citing_section(body: str) -> str:
    """The part of a publisher alert that lists the new, citing papers."""
    marker = CITING_RE.search(body)
    if not marker:
        return ""
    section = body[marker.end():]
    footer = FOOTER_RE.search(section)
    return section[: footer.start()] if footer else section


def publisher_blocks(body: str, is_html: bool) -> list[str]:
    """Split a citing section into one block per paper, by template."""
    section = citing_section(body)
    if not section:
        return []
    if not is_html:
        return re.split(r"-{20,}", section)
    if 'class="arttitle"' in section:  # Annual Reviews, Chicago, BioOne
        return section.split('class="arttitle"')[1:]
    # AAAS and Royal Society use cells, T&F lists, Wiley and HighWire paragraphs.
    for boundary in (r"(?i)<td[\s>]", r"(?i)<ul[\s>]"):
        if re.search(r"(?i)DOI:\s*10\.", section) and re.search(boundary, section):
            return re.split(boundary, section)
    return re.split(r"(?i)<p[\s>]", section)


def publisher_hits(body: str, is_html: bool) -> list[Hit]:
    hits = []
    for block in publisher_blocks(body, is_html):
        anchors = [
            (html.unescape(href), clean(text))
            for href, text in ANCHOR_RE.findall(block)
            if href.startswith("http")
        ]
        if is_html:
            text = clean(block)
        else:
            text = " ".join(block.split())
            anchors = [(u, "") for u in re.findall(r"https?://\S+", block)]
        dois = [d.lower() for d in TEXT_DOI_RE.findall(text)]
        title = next((t for _, t in anchors if len(t) > 15), "")
        if not title:
            strong = re.search(r"(?is)<strong>(.*?)</strong>", block)
            title = clean(strong.group(1)) if strong else ""
        if dois:
            hits.extend(Hit(title, None, doi) for doi in dict.fromkeys(dois))
        elif anchors:
            # Prefer a landing page over the PDF link when a template offers both.
            url = next((u for u, _ in anchors if "reprint" not in u), anchors[0][0])
            hit = make_hit(title, url)
            if hit.url:
                hits.append(hit)
        elif title and 'href="null/' in block.lower():
            # A HighWire templating fault left the links without a host.
            hits.append(Hit(title, None, None))
    return hits


def body_of(msg: email.message.Message) -> tuple[str, bool]:
    plain = ""
    for part in msg.walk():
        kind = part.get_content_type()
        if kind not in ("text/html", "text/plain"):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        try:
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except LookupError:
            text = payload.decode("utf-8", "replace")
        if kind == "text/html":
            return text, True
        plain = text
    return plain, False


def parse_message(msg: email.message.Message) -> tuple[str, list[Hit] | None]:
    """Return (sender, hits); hits is None for mail that is not a citation alert."""
    sender = email.utils.parseaddr(str(msg.get("from", "")))[1].lower()
    if sender == SCHOLAR:
        return sender, scholar_hits(body_of(msg)[0])
    if sender in PUBLISHERS or sender.endswith(HIGHWIRE_DOMAINS):
        return sender, publisher_hits(*body_of(msg))
    return sender, None


def iter_mbox(path: Path) -> Iterator[email.message.Message]:
    buf: list[bytes] = []
    with path.open("rb", buffering=1 << 20) as handle:
        for line in handle:
            if line.startswith(b"From ") and (
                line.startswith(b"From - ") or line.rstrip()[-4:].isdigit()
            ):
                if buf:
                    yield email.message_from_bytes(b"".join(buf))
                buf = []
                continue
            buf.append(line)
    if buf:
        yield email.message_from_bytes(b"".join(buf))


def expunged(msg: email.message.Message) -> bool:
    """True for a message Thunderbird has deleted but not yet compacted away."""
    try:
        return bool(int(str(msg.get("x-mozilla-status", "0")), 16) & 0x0008)
    except ValueError:
        return False


def sent_date(msg: email.message.Message) -> str:
    try:
        return email.utils.parsedate_to_datetime(str(msg.get("date"))).date().isoformat()
    except (TypeError, ValueError):
        return ""


def record(db: sqlite3.Connection, hit: Hit, sender: str, seen: str) -> None:
    normed = norm(hit.title)
    if hit.doi:
        key = "doi:" + hit.doi
    elif len(normed) >= 30:
        key = "title:" + normed
    else:  # short titles ("Editorial") collide across unrelated papers
        key = "url:" + (hit.url or normed)
    db.execute(
        "INSERT INTO papers VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
        "url = CASE WHEN url IS NULL OR url LIKE '%/click%' "
        "THEN coalesce(excluded.url, url) ELSE url END, "
        "title = CASE WHEN title = '' THEN excluded.title ELSE title END, "
        "norm = CASE WHEN norm = '' THEN excluded.norm ELSE norm END, "
        "seen = max(seen, excluded.seen)",
        (key, hit.doi, hit.url, hit.title, normed, sender, seen),
    )


def harvest(mbox: Path, db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    db.execute("DELETE FROM messages")
    for count, msg in enumerate(iter_mbox(mbox), start=1):
        if count % 50_000 == 0:
            db.commit()
            logger.info("%d messages read", count)
        if expunged(msg):
            continue
        sender, hits = parse_message(msg)
        if hits is None:
            continue
        db.execute(
            "INSERT INTO messages VALUES (?, ?, ?)",
            (str(msg.get("message-id", "")).strip(), sender, len(hits)),
        )
        seen = sent_date(msg)
        for hit in hits:
            record(db, hit, sender, seen)
    db.commit()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def follow_redirector(url: str) -> str | None:
    """Return where a mailer's click link leads, without fetching the destination."""
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(5):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with opener.open(request, timeout=20):
                return None  # a page of the mailer's own, not a redirect
        except urllib.error.HTTPError as err:
            location = err.headers.get("Location")
            if err.code not in (301, 302, 303, 307, 308) or not location:
                return None
        except (OSError, ValueError) as err:
            logger.debug("redirect failed: %s", err)
            return None
        url = urllib.parse.urljoin(url, location)
        if not url.startswith(("http://", "https://")):
            return None
        if not REDIRECTOR_RE.match(url):
            return url
    return None


def resolve(db: sqlite3.Connection, workers: int = 4) -> None:
    """Replace every click-tracking URL in the ledger with the real one."""
    rows = db.execute(
        "SELECT key, url FROM papers WHERE doi IS NULL AND url LIKE '%/click%'"
    ).fetchall()
    pending = [(key, url) for key, url in rows if REDIRECTOR_RE.match(url)]
    logger.info("resolving %d tracking links", len(pending))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        targets = pool.map(follow_redirector, (url for _, url in pending))
        for count, ((key, _), target) in enumerate(zip(pending, targets, strict=True), start=1):
            if target:
                url = clean_url(target)
                db.execute(
                    "UPDATE papers SET url = ?, doi = ? WHERE key = ?",
                    (url, url_doi(url), key),
                )
            if count % 200 == 0:
                db.commit()
                logger.info("%d links followed", count)
    db.commit()


def library_keys(library_db: Path) -> tuple[set[str], set[str]]:
    """DOIs and normalised titles the library already holds, read-only."""
    conn = sqlite3.connect(library_db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        dois: set[str] = set()
        titles: set[str] = set()
        for doi, title in conn.execute("SELECT doi, title FROM papers"):
            if doi:
                dois.add(doi.strip().lower())
            if len(normed := norm(title or "")) >= 30:
                titles.add(normed)
        return dois, titles
    finally:
        conn.close()


def write_batches(out: Path, stem: str, lines: list[str], size: int) -> None:
    for stale in out.glob(f"{stem}_*.txt"):
        stale.unlink()
    for number, start in enumerate(range(0, len(lines), size), start=1):
        chunk = lines[start : start + size]
        (out / f"{stem}_{number:03d}.txt").write_text("\n".join(chunk) + "\n", "utf-8")


def export(db: sqlite3.Connection, library_db: Path, out: Path, size: int) -> None:
    have_dois, have_titles = library_keys(library_db)
    doi_titles = {
        r[0] for r in db.execute("SELECT norm FROM papers WHERE doi IS NOT NULL")
        if len(r[0]) >= 30
    }
    dois: dict[str, None] = {}
    urls: dict[str, None] = {}
    unusable: list[str] = []
    held = 0
    query = "SELECT doi, url, title, norm FROM papers ORDER BY seen DESC, key"
    for doi, url, title, normed in db.execute(query):
        if (doi and doi in have_dois) or normed in have_titles:
            held += 1
        elif doi:
            dois[doi] = None
        elif normed in doi_titles:
            continue  # the same paper is already listed by DOI
        elif url and not REDIRECTOR_RE.match(url):
            urls[url] = None
        else:
            unusable.append(title)
    write_batches(out, "dois", list(dois), size)
    write_batches(out, "urls", list(urls), size)
    (out / "no_link.txt").write_text("".join(t + "\n" for t in unusable), "utf-8")
    logger.info(
        "new: %d DOIs, %d URLs, %d with no link; %d already in the library",
        len(dois), len(urls), len(unusable), held,
    )


def report(db: sqlite3.Connection) -> None:
    logger.info("sender: emails, emails with no paper found, papers listed")
    for sender, total, empty, found in db.execute(
        "SELECT sender, count(*), sum(papers = 0), sum(papers) FROM messages "
        "GROUP BY sender ORDER BY count(*) DESC"
    ):
        logger.info("  %s: %d, %d, %d", sender, total, empty, found)


def default_library_db() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "PaperBase" / "PaperBase" / "paperbase.db"


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--mbox", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--library-db", type=Path, default=None)
    parser.add_argument("--batch", type=int, default=5000, help="lines per list file")
    parser.add_argument("--export-only", action="store_true", help="reuse harvest.db")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    library_db = args.library_db or default_library_db()
    if not library_db.is_file():
        parser.error(f"library database not found: {library_db}")
    if args.batch < 1:
        parser.error("--batch must be at least 1")
    args.out.mkdir(parents=True, exist_ok=True)
    ledger = args.out / "harvest.db"
    if not args.export_only:
        if not args.mbox.is_file():
            parser.error(f"mbox not found: {args.mbox}")
    elif not ledger.is_file():
        parser.error(f"no ledger to export: {ledger}")

    db = sqlite3.connect(ledger)
    try:
        if not args.export_only:
            harvest(args.mbox, db)
        resolve(db)
        report(db)
        export(db, library_db, args.out, args.batch)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
