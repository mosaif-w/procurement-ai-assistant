"""Same supplier or not? Names here are different from the ones in the data set."""

import pytest

from procurement_ai.ingestion.vendor_matching import MATCH_THRESHOLD, best_match, similarity


@pytest.mark.parametrize("a, b", [
    ("Orion Corp.", "ORION Corporation Ltd"),
    ("North Star Trading L.L.C.", "Northstar Trading LLC"),
    ("Red-Oak Furniture", "Red Oak Furniture LLC"),
    ("Silver Harbor Foods", "Silver Harbour Foods LLC"),
    ("GreenLeafPaperLLC", "Green Leaf Paper LLC"),
    ("Delta Furn. Trdg", "Delta Furniture Trading"),
])
def test_same_supplier(a, b):
    assert similarity(a, b) >= MATCH_THRESHOLD


@pytest.mark.parametrize("a, b", [
    ("Falcon Bridge Office Supplies", "Falcon Crest Office Supplies"),
    ("Blue Dune Cleaning", "Blue Dune Catering"),
    ("Orion Corporation", "Onyx Corporation"),
    ("Acme", "Acme Corporation"),  # one word is too little evidence
])
def test_different_supplier(a, b):
    assert similarity(a, b) < MATCH_THRESHOLD


def test_a_tie_is_not_guessed():
    candidates = {1: ["Delta Trading East"], 2: ["Delta Trading West"]}
    assert best_match("Delta Trading", candidates) is None
    assert best_match("Delta Trading East LLC", candidates) == 1
