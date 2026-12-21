"""Memory: taught words, liked and corrected questions, saved conversations. Answers are never stored."""

import pytest

from procurement_ai.agent.memory import Lesson, Memory, lesson_in


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "memory.json")


@pytest.mark.parametrize("message, word, meaning", [
    ("when I say stationery I mean office supplies", "stationery", "office supplies"),
    ("Remember that PPE means safety equipment", "PPE", "safety equipment"),
    ("from now on, when i write 'the big three' i mean Acme, Palmline and Blue Dune",
     "the big three", "Acme, Palmline and Blue Dune"),
    ("toner means HP 26A Black Toner Cartridge CF226A", "toner", "HP 26A Black Toner Cartridge CF226A"),
])
def test_words_can_be_taught(message, word, meaning):
    assert lesson_in(message) == Lesson("teach", word, meaning)


@pytest.mark.parametrize("message", [
    "What does the late delivery clause mean?",
    "what the payment terms means for us",
    "How much did we spend with Acme in Q3?",
    "Forecast if we buy at market price",
    "does net 30 mean we pay in 30 days",
])
def test_questions_are_not_lessons(message):
    assert lesson_in(message) is None


def test_forget_and_show():
    assert lesson_in("forget what stationery means") == Lesson("forget", "stationery")
    assert lesson_in("forget everything you learned") == Lesson("forget all")
    assert lesson_in("what have you learned?") == Lesson("show")


def test_taught_words_are_swapped_in_and_kept(memory, tmp_path):
    memory.teach("stationery", "office supplies")
    memory.teach("PPE", "safety equipment")
    assert memory.with_words("How much stationery and ppe did we buy?") == \
        "How much office supplies and safety equipment did we buy?"
    assert memory.with_words("stationery-free") == "stationery-free"
    assert Memory(tmp_path / "memory.json").words == {"stationery": "office supplies", "ppe": "safety equipment"}
    assert memory.forget_word("Stationery") and not memory.forget_word("stationery")


def test_liked_questions_are_recalled_even_with_typos(memory):
    assert memory.learn("how shoukd i improve things", "What should we do to improve our procurement?", "liked")
    assert memory.recall("How shoukd I improve things?") == "What should we do to improve our procurement?"
    assert memory.recall("how should i improve things") == "What should we do to improve our procurement?"
    assert memory.recall("how should i improve the toner contract") is None
    assert memory.unlearn("how shoukd i improve things") and memory.recall("how shoukd i improve things") is None


@pytest.mark.parametrize("follow_up", ["and in q3?", "what about Palmline in that period", "put it in a pdf please now"])
def test_follow_ups_are_never_learned(memory, follow_up):
    assert not memory.learn(follow_up, "What did we spend with Acme in Q3?", "liked")
    assert memory.recall(follow_up) is None


def test_only_the_understanding_is_stored(memory, tmp_path):
    memory.learn("what did we spend on paper this year", "What did we spend on Double A copy paper in 2026?", "corrected")
    saved = (tmp_path / "memory.json").read_text(encoding="utf-8")
    assert "AED" not in saved and "corrected" in saved


def test_conversations_are_saved_newest_first(memory, tmp_path):
    memory.save_conversation("1", [{"asked": "first question", "text": "a"}])
    memory.save_conversation("2", [{"asked": "second question", "text": "b"}])
    memory.save_conversation("1", [{"asked": "first question", "text": "a"}, {"asked": "and in q3?", "text": "c"}])
    again = Memory(tmp_path / "memory.json")
    assert [c["id"] for c in again.conversations] == ["1", "2"]
    assert len(again.conversation("1")) == 2
    again.delete_conversation("2")
    assert [c["id"] for c in again.conversations] == ["1"]


def test_long_questions_with_them_are_learned(memory):
    message = "make a report based on the forecast if we keep purchasing from them without overpaying"
    assert memory.learn(message, "Compare spend as now with spend at market prices.", "liked")
    assert memory.recall(message.replace("purchasing", "purchsing")) == "Compare spend as now with spend at market prices."


@pytest.mark.parametrize("word", ["100", "acme", "Palmline", "Cleaning", "Q3"])
def test_numbers_and_real_names_cannot_be_taught(tmp_path, word):
    from procurement_ai.agent.assistant import Assistant
    from tests.test_understanding import ScriptedModel, tools as _  # noqa: F401
    from procurement_ai.agent.tools import Toolbox
    assistant = Assistant(Toolbox(), ScriptedModel(), memory=Memory(tmp_path / "memory.json"))
    answer = assistant.ask(f"remember that {word} means something else")
    assert not answer.answered and "can't give" in answer.text and assistant.memory.words == {}
    assert assistant.ask("when I say stationery I mean office supplies").answered
