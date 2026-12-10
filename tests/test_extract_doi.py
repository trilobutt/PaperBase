"""DOI extraction stops at control characters, which some PDFs put straight after a link."""
from paperbase.core.metadata import PdfText, extract_doi
from paperbase.core.scraper import _strip_doi


def _pdf(text: str) -> PdfText:
    return PdfText(pages=[text], xmp={}, sha256="", ok=True)


def test_trailing_backspace_is_not_part_of_the_doi() -> None:
    # Verbatim shape from revistas.ucm.es PDFs that crashed the alert import.
    pdf = _pdf("Botanica Complutensis\nhttps://doi.org/10.5209/mbot.94857\x08\nAbstract")
    assert extract_doi(pdf) == "10.5209/mbot.94857"


def test_any_control_character_ends_the_doi() -> None:
    for ch in ("\x00", "\x08", "\x1b", "\x7f"):
        assert extract_doi(_pdf(f"doi: 10.1387/ekaia.25152{ch}tail")) == "10.1387/ekaia.25152"


def test_scraped_doi_with_control_character_is_cut_clean() -> None:
    assert _strip_doi("https://doi.org/10.5565/rev/jhsgl.44\x08") == "10.5565/rev/jhsgl.44"
