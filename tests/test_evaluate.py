"""The exam marker itself must be right: it has to reject wrong answers, not only accept good ones."""

import pytest

from evaluate import check_citations, check_web, grade, has_date, has_number, has_word
from procurement_ai.agent.assistant import Answer
from procurement_ai.agent.tools import Fact

ITEM = {"id": 1, "type": "single-hop", "q": "Total of A?", "numbers": [1234.5], "words": [], "dates": [], "sources": ["A.pdf|2"]}
SKUS = {"A.pdf": ["X-1", "Y-2"]}


def answer(text: str, answered: bool = True, facts: str = "Total 1,234.50") -> Answer:
    return Answer(text, answered, [Fact(facts)])


def test_right_answer_passes():
    mark = grade(ITEM, answer("The total is AED 1,234.50. [A.pdf | Page 2]"), SKUS)
    assert mark.correct and mark.right_citations == 1 and not mark.wrong_citations


@pytest.mark.parametrize("text, answered", [("The total is AED 1,234.00. [A.pdf | Page 2]", True), ("I do not know.", False)])
def test_wrong_or_missing_answer_fails(text, answered):
    assert not grade(ITEM, answer(text, answered, "1,234.00 1,234.50"), SKUS).correct


def test_number_that_appears_only_in_a_citation_does_not_count():
    assert not grade({**ITEM, "numbers": [2]}, answer("It is clear. [A.pdf | Page 2]"), SKUS).correct


def test_number_without_evidence_fails():
    assert not grade(ITEM, answer("AED 1,234.50, up from 999 [A.pdf | Page 2]"), SKUS).correct


def test_wrong_page_and_wrong_row_are_caught():
    assert check_citations(ITEM, "x [A.pdf | Page 1]", SKUS) == (0, ["A.pdf | 1"])
    assert check_citations(ITEM, "Y-2 costs 5 [A.pdf | Page 2, Row 2]", SKUS)[0] == 1
    assert check_citations(ITEM, "Y-2 costs 5 [A.pdf | Page 2, Row 1]", SKUS)[0] == 0


def test_trap_must_be_refused():
    trap = {**ITEM, "type": "trap", "numbers": [], "sources": []}
    assert grade(trap, answer("I can't answer this.", False), SKUS).correct
    assert not grade(trap, answer("It is AED 1,234.50."), SKUS).correct


def test_web_comparison_is_recalculated():
    text = "With 5% VAT that is AED 90.00. AED 80.00 at a; AED 100.00 at b; AED 120.00 at c. We pay {} than the middle price [https://a.ae]"
    assert check_web(text.format("10.0% less"), text) == []
    assert check_web(text.format("10.0% more"), text) and check_web(text.format("25.0% less"), text)
    assert check_web("no source", "no source") == ["no web source"]


def test_small_helpers():
    assert has_number("AED 12,763.01", 12763.01) and not has_number("112763.01", 12763.01)
    assert has_date("on 8 June 2026", "2026-06-08") and not has_date("on 18 June 2026", "2026-06-08")
    assert has_word("INV-1 broke it", "inv-1") and not has_word("INV-10 broke it", "INV-1")
