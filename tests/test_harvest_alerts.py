import email.message
import sqlite3
from pathlib import Path

import pytest

from tools import harvest_alerts as ha


def _msg(sender: str, body: str, subtype: str = "html") -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["Date"] = "Thu, 03 Dec 2026 10:10:55 +0000"
    msg.set_content(body, subtype=subtype)
    return msg


def _hits(sender: str, body: str, subtype: str = "html") -> list[ha.Hit]:
    hits = ha.parse_message(_msg(sender, body, subtype))[1]
    assert hits is not None
    return hits


@pytest.mark.parametrize(
    ("url", "doi"),
    [
        ("https://onlinelibrary.wiley.com/doi/abs/10.1111/geb.13579", "10.1111/geb.13579"),
        ("https://academic.oup.com/mbe/advance-article/doi/10.1093/molbev/msab1/6123456",
         "10.1093/molbev/msab1"),
        ("https://royalsocietypublishing.org/doi/10.1098/rspb.2020.1/123456/Some-title",
         "10.1098/rspb.2020.1"),
        ("https://www.biorxiv.org/content/10.1101/2021.01.14.426715v1.full.pdf",
         "10.1101/2021.01.14.426715"),
        ("https://www.nature.com/articles/s41586-020-1234-5", "10.1038/s41586-020-1234-5"),
        ("https://iwaponline.com/jwcc/article/doi/10.2166/wcc.2020.263/73210/how-to",
         "10.2166/wcc.2020.263"),
        ("https://journals.sagepub.com/doi/pdf/10.1177/02645505251329052",
         "10.1177/02645505251329052"),
        ("https://iopscience.iop.org/article/10.1088/1755-1315/1072/1/012001/meta",
         "10.1088/1755-1315/1072/1/012001"),
        ("https://www.taylorfrancis.com/chapters/edit/10.4324/9781003132417-4/graphic-x",
         "10.4324/9781003132417-4"),
        ("https://www.biorxiv.org/content/biorxiv/early/2021/01/14/2021.01.14.426715.full.pdf",
         "10.1101/2021.01.14.426715"),
        ("https://www.sciencedirect.com/science/article/pii/S0003347226003210", None),
    ],
)
def test_url_doi(url: str, doi: str | None) -> None:
    assert ha.url_doi(url) == doi


def test_clean_url_strips_tracking_and_keeps_identifiers() -> None:
    url = "https://journals.example.org/article?id=7&utm_source=x&casa_token=abc#sec"
    assert ha.clean_url(url) == "https://journals.example.org/article?id=7"
    highwire = "http://www.sciencemag.org/cgi/content/full/335/6071/936??sa_campaign=Email/cit"
    assert ha.clean_url(highwire) == "http://www.sciencemag.org/cgi/content/full/335/6071/936"


def test_clean_url_reduces_google_books_to_the_volume() -> None:
    url = "https://books.google.com/books?hl=en&lr=&id=Ab12&oi=fnd&pg=PA1&sig=zz"
    assert ha.clean_url(url) == "https://books.google.com/books?id=Ab12"


def test_scholar_unwraps_redirect_and_handles_arxiv() -> None:
    body = (
        '<h3></h3><h3><span>[HTML]</span> <a href="https://scholar.google.com/scholar_url?'
        'url=https://www.sciencedirect.com/science/article/pii/S0003&amp;hl=en&amp;sa=X" '
        'class="gse_alrt_title">Atmospheric tides entrain insect rhythms</a></h3>'
        '<h3><a href="https://scholar.google.com/scholar_url?url=https://arxiv.org/pdf/'
        '2101.00001&amp;hl=en">A preprint</a></h3>'
    )
    first, second = _hits(ha.SCHOLAR, body)
    assert first.url == "https://www.sciencedirect.com/science/article/pii/S0003"
    assert first.title == "Atmospheric tides entrain insect rhythms"
    assert second.url == "https://arxiv.org/pdf/2101.00001"
    assert second.doi is None


def test_publisher_cells_skip_the_cited_article() -> None:
    body = (
        "<p>notified when citing articles become available for the article:</p>"
        "<table><tr><td><p>Seed</p><p>DOI: 10.1126/science.seed</p></td></tr></table>"
        "<h2>The following citing publications have been published:</h2>"
        '<table><tr><td><p><a href="https://t.example/ls/click?x=1">A first citing paper</a>'
        "</p><p>DOI: 10.1016/j.pacs.2026.100831</p></td></tr>"
        '<tr><td><p><a href="https://t.example/ls/click?x=2">A second citing paper</a></p>'
        "<p>DOI: 10.1111/ppl.70397</p></td></tr></table>"
    )
    hits = _hits("aaas@alerts.sciencepubs.org", body)
    assert [h.doi for h in hits] == ["10.1016/j.pacs.2026.100831", "10.1111/ppl.70397"]


def test_publisher_plain_text() -> None:
    body = (
        "become available for the article:\nSeed\nhttp://dx.doi.org/10.1073/pnas.seed\n"
        "----------------------------------------------------------------------\n"
        "The following citing publications have been published:\n"
        "----------------------------------------------------------------------\n"
        "Biomass tar\nPLOS One (2026)\nhttps://dx.doi.org/10.1371/journal.pone.0343618\n"
        "----------------------------------------------------------------------\n"
        "To manage your alert subscriptions, please visit:\nhttps://pnas.org/settings\n"
    )
    hits = _hits("no-reply@pnas.nas.edu", body, "plain")
    assert [h.doi for h in hits] == ["10.1371/journal.pone.0343618"]


def test_highwire_takes_the_result_and_its_landing_page() -> None:
    body = (
        "<p><strong>Seed paper title here</strong><br/>"
        '<a href="http://www.pnas.org/cgi/content/full/1/1?ct">[Full Text]</a></p>'
        "<strong><font>Result:</font></strong><p><strong>Impact of a mass extinction</strong>"
        '<br/><a href="http://www.pnas.org/cgi/content/full/2/2?ct">[Full Text]</a>'
        '<a href="http://www.pnas.org/cgi/reprint/2/2?ct">[PDF]</a></p>'
        "<p>This message was sent to someone.</p>"
    )
    (hit,) = _hits("pnas-mailer@alerts.highwire.org", body)
    assert hit.url == "http://www.pnas.org/cgi/content/full/2/2"
    assert hit.title == "Impact of a mass extinction"


def test_highwire_hostless_links_keep_the_title() -> None:
    body = (
        "<strong>Results:</strong><p><strong>Robot swarms adapt to changes</strong><br/>"
        '<A HREF="null/cgi/content/full/6/56/eabf1416">[Full Text]</A></p>'
        "<p>This message was sent to someone.</p>"
    )
    (hit,) = _hits("science-mailer@aaas-alerts.org", body)
    assert (hit.title, hit.url, hit.doi) == ("Robot swarms adapt to changes", None, None)


def test_other_mail_is_not_an_alert() -> None:
    assert ha.parse_message(_msg("someone@example.org", "<p>10.1/x</p>"))[1] is None


def test_a_later_run_never_loses_harvested_papers(tmp_path: Path) -> None:
    mbox = tmp_path / "Alerts"
    body = '<h3><a href="https://example.org/p/1">A paper worth keeping</a></h3>'
    separator = b"From - Thu Dec 03 10:10:55 2026\n"
    mbox.write_bytes(separator + _msg(ha.SCHOLAR, body).as_bytes())
    db = sqlite3.connect(":memory:")
    ha.harvest(mbox, db)
    mbox.write_bytes(b"")  # the mail has since been deleted
    ha.harvest(mbox, db)
    assert db.execute("SELECT url FROM papers").fetchall() == [("https://example.org/p/1",)]
    db.close()


def test_export_skips_library_holdings_and_tracking_urls(tmp_path: Path) -> None:
    library = tmp_path / "library.db"
    lib = sqlite3.connect(library)
    lib.execute("CREATE TABLE papers (doi TEXT, title TEXT)")
    lib.execute("INSERT INTO papers VALUES ('10.1111/HELD', '')")
    lib.commit()
    lib.close()
    db = sqlite3.connect(":memory:")
    db.executescript(ha.SCHEMA)
    for hit in (
        ha.Hit("Held already", None, "10.1111/held"),
        ha.Hit("A new paper", None, "10.1111/new"),
        ha.Hit("Linked only", "https://example.org/paper/9", None),
        ha.Hit("Still tracked", "https://t.example/ls/click?x=1", None),
    ):
        ha.record(db, hit, "s", "2026-01-01")
    ha.export(db, library, tmp_path, 10)
    db.close()
    assert (tmp_path / "dois_001.txt").read_text("utf-8") == "10.1111/new\n"
    assert (tmp_path / "urls_001.txt").read_text("utf-8") == "https://example.org/paper/9\n"
