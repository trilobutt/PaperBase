from pathlib import Path

from paperbase.core.organiser import compute_destination
from tests.conftest import make_paper


def test_crossref_markup_and_line_breaks_leave_a_valid_name() -> None:
    paper = make_paper(
        title="Sibling inhibition in\n                    <i>Pseudomonas aeruginosa</i>.",
        authors=["Buonomo, A."],
        journal="J. Sci. ",
        year=2026,
    )
    dest = compute_destination(paper, Path("/lib"), "{journal}/{year}/{author}_{title}.pdf")
    assert dest == Path("/lib/J. Sci/2026/Buonomo_Sibling inhibition in Pseudomonas aeruginosa.pdf")
