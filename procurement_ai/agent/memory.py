"""What the assistant remembers between visits: past conversations, and what it has learned about the way you ask.

It learns only how to understand a message, never an answer. Every answer is still worked out from the
documents each time, so a remembered question always gets today's figures and citations.
- Words you teach ("when I say stationery I mean office supplies") are swapped in before a message is read.
- A message you liked the answer to (thumbs up) is understood the same way next time, without the model.
- A message you corrected ("I meant ...") is understood as your correction next time.
- A thumbs down makes it forget how it understood that message.
Everything is kept in one file on this computer.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from threading import Lock

from ..config import DB_PATH

MEMORY_FILE = DB_PATH.with_name("memory.json")
SIMILAR = 0.92            # messages this alike (small typos) count as the same message
MAX_CONVERSATIONS = 50
FOLLOW_UP = re.compile(r"^\s*(and|also|what about|how about|same|then)\b", re.IGNORECASE)
POINTS_BACK = re.compile(r"\b(that|those|these|it|them|same|previous|last one)\b", re.IGNORECASE)  # only in short messages
LONG = 9  # words; a message this long usually says what it is about

# Teaching words: "when I say X I mean Y", "remember that X means Y", "X means Y".
TEACH = [re.compile(p, re.IGNORECASE) for p in (
    r"^\s*(?:please\s+)?(?:remember|note|learn)(?:\s+that)?[:,]?\s+[\"']?(?P<word>[\w &/.-]{2,40}?)[\"']?\s+"
    r"(?:means|is the same as|stands for|=)\s+[\"']?(?P<meaning>[\w &/.,()-]{2,80}?)[\"']?\s*[.!]?\s*$",
    r"^\s*(?:from now on,?\s+)?(?:when|whenever|if)\s+i\s+(?:say|write|type)\s+[\"']?(?P<word>[\w &/.-]{2,40}?)[\"']?,?\s+"
    r"i\s+mean\s+[\"']?(?P<meaning>[\w &/.,()-]{2,80}?)[\"']?\s*[.!]?\s*$",
    r"^\s*[\"']?(?P<word>[\w &/.-]{2,40}?)[\"']?\s+(?:means|stands for)\s+[\"']?(?P<meaning>[\w &/.,()-]{2,80}?)[\"']?\s*[.!]?\s*$",
)]
FORGET = re.compile(r"^\s*(?:please\s+)?forget\s+(?:(?:what|that)\s+)?[\"']?(?P<word>[\w &/.-]{2,40}?)[\"']?(?:\s+means)?\s*[.!]?\s*$",
                    re.IGNORECASE)
FORGET_ALL = re.compile(r"^\s*(?:please\s+)?forget\s+(?:everything|all)(?:\s+you(?:'ve| have)?\s+learn(?:ed|t))?\s*[.!]?\s*$", re.IGNORECASE)
SHOW = re.compile(r"^\s*(?:what|which)\s+(?:have\s+you|did\s+you|do\s+you)\s+(?:learn(?:ed|t)?|remember|know about me)\b"
                  r"|^\s*show\s+(?:me\s+)?(?:what\s+you(?:'ve| have)?\s+learn(?:ed|t)|your\s+memory)\b", re.IGNORECASE)


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


@dataclass(frozen=True)
class Lesson:
    """A taught word, or what to do with a message about memory."""
    kind: str      # "teach", "forget", "forget all" or "show"
    word: str = ""
    meaning: str = ""


def lesson_in(message: str) -> Lesson | None:
    if SHOW.search(message):
        return Lesson("show")
    if FORGET_ALL.match(message):
        return Lesson("forget all")
    if found := FORGET.match(message):
        return Lesson("forget", found["word"].strip())
    for pattern in TEACH:
        if (found := pattern.match(message)) and not re.search(r"\?|\b(what|how|why|which|who|does|do|did)\b", message,
                                                                  re.IGNORECASE):
            return Lesson("teach", found["word"].strip(), found["meaning"].strip())
    return None


class Memory:
    def __init__(self, path: Path = MEMORY_FILE) -> None:
        self.path = path
        self._lock = Lock()
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.words: dict[str, str] = saved.get("words", {})
        self.understood: dict[str, dict] = saved.get("understood", {})   # plain message -> {"as": question, "how": ...}
        self.conversations: list[dict] = saved.get("conversations", [])

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"words": self.words, "understood": self.understood, "conversations": self.conversations}
        self.path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")

    # --- Words ---------------------------------------------------------------------------------

    def teach(self, word: str, meaning: str) -> None:
        with self._lock:
            self.words[word.lower()] = meaning
            self._save()

    def forget_word(self, word: str) -> bool:
        with self._lock:
            found = self.words.pop(word.lower(), None) is not None
            self._save()
            return found

    def with_words(self, message: str) -> str:
        """The message with every taught word replaced by what it means. Longer words are replaced first."""
        for word in sorted(self.words, key=len, reverse=True):
            message = re.sub(rf"(?<![\w-]){re.escape(word)}(?![\w-])", self.words[word], message, flags=re.IGNORECASE)
        return message

    # --- How messages are understood -----------------------------------------------------------

    @staticmethod
    def can_learn(message: str) -> bool:
        """Short follow-ups such as 'and in Q3?' depend on the conversation, so they are never learned."""
        words = len(message.split())
        return words >= 4 and not FOLLOW_UP.search(message) and (words >= LONG or not POINTS_BACK.search(message))

    def learn(self, message: str, question: str, how: str) -> bool:
        """Understand `message` as `question` from now on. `how` is 'liked' or 'corrected'."""
        if not self.can_learn(message) or not question.strip():
            return False
        with self._lock:
            self.understood[_plain(message)] = {"as": question.strip(), "how": how, "when": f"{datetime.now():%Y-%m-%d %H:%M}"}
            self._save()
        return True

    def unlearn(self, message: str) -> bool:
        with self._lock:
            found = self.understood.pop(_plain(message), None) is not None
            self._save()
            return found

    def recall(self, message: str) -> str | None:
        """How a message was understood before, if it was liked or corrected. Small typos still match."""
        if not self.can_learn(message):
            return None
        key = _plain(message)
        if key in self.understood:
            return self.understood[key]["as"]
        best = max(self.understood, key=lambda known: SequenceMatcher(None, key, known).ratio(), default=None)
        if best and SequenceMatcher(None, key, best).ratio() >= SIMILAR:
            return self.understood[best]["as"]
        return None

    def forget_all(self) -> None:
        with self._lock:
            self.words, self.understood = {}, {}
            self._save()

    def summary(self) -> str:
        if not self.words and not self.understood:
            return ("I have not learned anything yet. Teach me a word (\"when I say stationery I mean office supplies\"), "
                    "give an answer a thumbs up, or correct me with a thumbs down.")
        lines = []
        if self.words:
            lines.append("Words you taught me:")
            lines += [f"- \"{word}\" means \"{meaning}\"" for word, meaning in sorted(self.words.items())]
        if self.understood:
            lines.append(f"Questions I now understand your way ({len(self.understood)}):")
            lines += [f"- \"{message}\" -> {entry['as']} ({entry['how']} on {entry['when']})"
                      for message, entry in list(self.understood.items())[-10:]]
        lines.append("I learn how to read your questions, never the answers: every answer is worked out again from the documents.")
        return "\n".join(lines)

    # --- Conversations --------------------------------------------------------------------------

    def save_conversation(self, number: str, turns: list[dict]) -> None:
        """Keep a conversation so it can be opened again later. The newest is first."""
        if not turns:
            return
        with self._lock:
            self.conversations = [c for c in self.conversations if c["id"] != number]
            self.conversations.insert(0, {"id": number, "title": turns[0]["asked"][:60],
                                          "when": f"{datetime.now():%Y-%m-%d %H:%M}", "turns": turns})
            del self.conversations[MAX_CONVERSATIONS:]
            self._save()

    def conversation(self, number: str) -> list[dict]:
        return next((c["turns"] for c in self.conversations if c["id"] == number), [])

    def delete_conversation(self, number: str) -> None:
        with self._lock:
            self.conversations = [c for c in self.conversations if c["id"] != number]
            self._save()
