"""The question screen, run without a browser or a language model."""

import pytest
from streamlit.testing.v1 import AppTest

from procurement_ai.agent.assistant import Answer, Step
from procurement_ai.agent.tools import Toolbox
from procurement_ai.config import DB_PATH, MODELS_DIR, ROOT
from procurement_ai.reporting.overview import overview

if not (DB_PATH.exists() and MODELS_DIR.exists()):
    pytest.skip("run the ingestion first", allow_module_level=True)


class StandIn:
    tools = None
    memory = None  # the screen test never reads or writes the real memory file
    asked: list = []

    def __init__(self, *args, **kwargs):
        pass

    def warm_up(self):
        pass

    def ask(self, question, progress, history):
        StandIn.asked.append((question, history))
        return Answer("AED 5.00 [INV-ACM-0001.pdf | Page 1]", True, steps=[Step("purchase_totals", {}, "1 facts", 0.1)], understood="Clear question?")


@pytest.fixture
def screen(monkeypatch):
    StandIn.tools, StandIn.asked = StandIn.tools or Toolbox(), []
    monkeypatch.setattr("procurement_ai.agent.assistant.Assistant", StandIn)
    return AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()


def test_start_screen_shows_figures_and_examples(screen):
    assert not screen.exception
    assert [m.label for m in screen.metric] == ["Invoices", "Spend before VAT", "Billing problems", "Next 30 days"]
    assert (screen.metric[0].value, screen.metric[2].value) == ("153", "6")


def test_question_answer_and_follow_up(screen):
    screen.chat_input[0].set_value("acme spend").run()
    screen.chat_input[0].set_value("and q3").run()
    assert not screen.exception and len(screen.chat_message) == 4
    assert StandIn.asked[0] == ("acme spend", []) and StandIn.asked[1][1][0][0] == "Clear question?"
    assert "`INV-ACM-0001.pdf | Page 1`" in screen.chat_message[1].markdown[0].value
    assert not screen.metric
    next(b for b in screen.button if b.label == "New conversation").click().run()
    assert not screen.chat_message


def test_figures_match_the_tools():
    tools = Toolbox()
    figures = overview(tools)
    assert f"AED {figures.spend_aed:,.2f} before VAT" in tools.purchase_totals().facts[0].text
    assert f"{figures.problems} discrepancies" in tools.compliance_auditor().facts[0].text
