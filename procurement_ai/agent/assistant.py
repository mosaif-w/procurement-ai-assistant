"""The assistant: choose tools, collect facts, write an answer, then check the answer.

A short or messy message is first turned into one clear question (see understanding.py).
The model decides which tools to use and puts facts into words. It is not trusted
with numbers, citations or the decision that something is true:
  * citations are inserted by code from the numbered facts the model points to;
  * an answer containing a number that is not in the facts is rejected;
  * facts that do not answer the question are not shown;
  * a written sentence is shown only if a second look confirms that the evidence says it;
  * with no facts, the assistant says so instead of answering.
"""

import json
import re
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

import ollama

from .. import llm_server
from ..reporting.answer_pdf import Evidence, Lookup, file_name
from ..retrieval.search import find_identifiers
from . import tools as toolbox_module
from . import understanding
from .lookup import NotFound, numbers_in, words_in
from .memory import Lesson, Memory, lesson_in
from .tools import TOOL_SPECS, Fact, Toolbox, ToolResult

MODEL = "qwen3:4b-instruct"
MAX_STEPS = 5          # circuit breaker: rounds of tool use per question
MAX_SECONDS = 150      # circuit breaker: total time for using tools
TOOL_TIMEOUT = 90
MAX_FACTS = 10
TOOL_PREVIEW = 350     # characters of a tool result shown while choosing the next tool
PICK_PREVIEW = 170     # characters of each fact shown while picking the useful ones
OPTIONS = {"temperature": 0, "seed": 1, "num_ctx": 6144}
FILTERS = ("category", "vendor", "item", "kind")
NO_FILTER = re.compile(r"(all|any|every|total|overall|none|null)( (categories|vendors|suppliers|items|products|kinds))?", re.IGNORECASE)
RANK_QUESTION = re.compile(r"\b(?:which|what|top|by|per|each|most expensive)\b(?: \w+)? (item|product|supplier|vendor|category|month)", re.IGNORECASE)
# Lists people ask for without saying 'rank': the words, what to list, and the filter that makes the list pointless.
LISTS = ((re.compile(r"\b(items?|products?|things?)\b.*\b(buy|bought|purchased?|order)|\bwhat (do|did|have|are) we (buy|bought|order|purchas)", re.IGNORECASE), "item", "item"),
         (re.compile(r"\b(biggest|largest|highest|smallest|lowest|top|list|show)\b.*\binvoices?\b", re.IGNORECASE), "invoice", ""),
         (re.compile(r"\b(list|all|our|each|every|biggest|largest|main)\b.*\b(suppliers?|vendors?)\b", re.IGNORECASE), "supplier", "vendor"),
         (re.compile(r"\bwhere\b.*\bspend", re.IGNORECASE), "category", "category"))
GROUPS = {"supplier", "vendor", "category", "item", "month", "invoice"}
LOWEST = re.compile(r"\b(smallest|lowest|least|cheapest|fewest)\b", re.IGNORECASE)
BY_PRICE = re.compile(r"\b(priciest|cheapest|(most|least) expensive|(highest|lowest) (unit )?price)\b", re.IGNORECASE)
PERIOD_TOOLS = {"savings_forecast", "problem_forecast", "recommendations", "spend_forecast", "purchase_totals", "compliance_auditor", "anomaly_scan", "compare_market_price", "create_report"}
# 'If the problems continue': the cost of the problems carried forward, not the spend forecast.
CONTINUING_PROBLEMS = re.compile(r"\b(problems?|issues?|errors?|mistakes?|overcharg\w*|duplicates?|discrepanc\w*)\b.*\b(continue[sd]?|"
                                 r"keeps? (happening|going|on)|carry on|go(es)? on|same rate|persist\w*|repeat\w*|not fixed)\b"
                                 r"|\b(continue[sd]?|keeps? happening|persist\w*)\b.*\b(problems?|issues?|overcharg\w*|duplicates?)\b",
                                 re.IGNORECASE)
# 'Forecast if we buy at market price': spend as now next to spend without overpaying.
SAVINGS_ASK = re.compile(r"\b(without overpaying|stop(ped)? overpaying|not overpay\w*|at (the )?(actual |real |online |current )?market "
                         r"(price|rate)s?|market (price|rate)s? (instead|only)|what (could|would|might) we save|how much (could|can|"
                         r"would|will|might) we save|potential sav\w*|possible sav\w*|best case|cheapest prices?)\b", re.IGNORECASE)
SAVINGS_FUTURE = re.compile(r"\b(forecast\w*|next|future|coming|from now|going forward|keep (buying|purchasing|ordering)|"
                            r"continue|scenario|would|could|save|saving\w*|best case)\b", re.IGNORECASE)
# 'how much will we spend in 2029': the answer is why that cannot be forecast, and the longest forecast that can.
OUT_OF_REACH = re.compile(r"A forecast (for|until) .+ is not possible\.")
# Questions about the signed terms, answered from the contract records rather than by searching text.
CONTRACT_TERMS = re.compile(r"\b(price cap|price limit|raise (its |their )?prices?|increase (its |their )?prices?|payment terms?|"
                            r"pay(ment)? within|contracts? (end|ends|ending|expire|expires|expiring|start|starts|run|runs|renew\w*)|"
                            r"(end|expiry|expiration|start|renewal) dates?|when does .*contract)\b", re.IGNORECASE)
# Two totals compared: the difference is worked out in code.
COMPARISON = re.compile(r"\b(more|less|higher|lower|bigger|smaller)\b.*\bthan\b|\bdifference\b|\bcompared? (with|to)\b|\bvs\.?\b|"
                        r"\bversus\b|\b(go|went|gone) (up|down)\b|\b(increase|decrease|grow|grew|drop|dropped|fell|rose)\b",
                        re.IGNORECASE)
# Which contract term a question is about, so the right one is shown without asking the model.
TERM_KINDS = ((re.compile(r"\b(end|ends|ending|expir\w*|start\w*|runs?|renew\w*|valid|how long)\b", re.IGNORECASE), "Contract CON-"),
              (re.compile(r"\b(payment|pay|paid|due)\b", re.IGNORECASE), "Payment terms in"),
              (re.compile(r"\b(cap|limit|raise|increase|prices?)\b", re.IGNORECASE), "Price limit in"),
              (re.compile(r"\b(deliver\w*|late|delay\w*|credit)\b", re.IGNORECASE), "Delivery in"))
# 'Who supplies our helmets?' is answered from the purchases of that item.
WHO_SELLS = re.compile(r"\bwho (supplies|sells|provides|delivers)\b|\bwhich (supplier|vendor|company) (supplies|sells|provides|delivers)\b|"
                       r"\b(supplier|vendor|seller) (of|for)\b|\bwho do we buy\b|\bwhere do we (buy|get)\b", re.IGNORECASE)
# Clauses that are not among the stored terms: these are read from the contract text.
OTHER_CLAUSES = re.compile(r"\b(notice|terminat\w*|cancel\w*|reject\w*|defect\w*|warrant\w*|return\w*|discount\w*|confidential\w*|"
                           r"dispute\w*|insurance|penalt\w*|liabilit\w*|govern\w*|law|jurisdiction|force majeure|assign\w*|audit rights?)\b",
                           re.IGNORECASE)
# A request for a forecast, as opposed to a sentence that only mentions a future year.
FORECAST_WORDS = re.compile(r"\b(forecast\w*|predict\w*|project\w*|expect\w*|estimat\w*|will|going to|gonna|sav(e|ing|ings)|next|"
                            r"coming|upcoming|future)\b",
                            re.IGNORECASE)
LIMIT_WORDS = re.compile(r"\b(cap|limit|raise|increase)\b", re.IGNORECASE)
# 'What share of our spend...' is answered by the share the totals already carry.
SHARE = re.compile(r"\b(share|proportion|portion)\b|\bpercent(age)? of\b|%\s*of\b", re.IGNORECASE)
# 'How many suppliers do we have?' is answered with the numbered list.
COUNT_NAMES = re.compile(r"\bhow many (different |distinct )?(suppliers|vendors|categories)\b|\bhow many (different|distinct) "
                         r"(items|products)\b|\b(list|name|show)( me)?( all)?( of)? (our |the )?(suppliers|vendors|categories|items|"
                         r"products)\b", re.IGNORECASE)
# Words that ask about the future. With a period that is not over yet, the forecast answers.
FUTURE_ASK = re.compile(r"\b(forecast\w*|predict\w*|project\w*|expect\w*|estimat\w*|will|going to|gonna|budget\w*|next|coming|"
                        r"upcoming|rest of|remainder|whole year|full year|by the end)\b", re.IGNORECASE)
WHAT_IF = re.compile(r"\bif\b.*?(\d+(?:\.\d+)?) ?(?:%|percent)", re.IGNORECASE)
FALLING = re.compile(r"\b(less|fewer|lower|down|drops?|falls?|fell|cuts?|decreases?|decreased|reduced?|cheaper)\b", re.IGNORECASE)
# Calculated facts that must be shown when the question is about them, whatever the model picks. Not for 'the new price after a
# 12% rise' or 'why did it rise': those assume something that our documents may not say.
ASSUMES = re.compile(r"%|\b(new|why|after|if)\b", re.IGNORECASE)
PRICE_CHANGE = re.compile(r"\bprices?\b.*\b(go|goes|gone|going|went|changed?|rise|risen|rose|rising|over time|trend|increased?)\b|\bmore expensive\b|\bover time\b", re.IGNORECASE)
CONTRACT_PRICE = re.compile(r"\b(contract|agreed|normal|fair) price|price\b.*\bcontract\b", re.IGNORECASE)
KEEPS_TO_IT = re.compile(r"\b(stick|sticking|stuck|comply|complies|compliant|follow(s|ed|ing)?|respect(s|ed|ing)?|honou?r(s|ed|ing)?|break(s|ing)?|broke|violat\w+|kept|keeping|within)\b", re.IGNORECASE)
AVERAGE = re.compile(r"\b(average|avg|mean)\b", re.IGNORECASE)
NUMBER_WORDS = {word: n for n, word in enumerate(("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), 2)}
_COUNT = rf"(\d{{1,2}}|{'|'.join(NUMBER_WORDS)})"
HOW_MANY = re.compile(rf"\btop {_COUNT}\b|\b{_COUNT} (?:biggest|largest|highest|smallest|lowest|most|least|cheapest|priciest|top|best|main)\b", re.IGNORECASE)
PRICE_LIMIT = re.compile(r"\b(supposed|should|normal|fair|expected|agreed|contract|allowed)\b", re.IGNORECASE)
NOT_FOUND = "I can't answer this from the available evidence."


def _answer_schema(fact_count: int) -> dict:
    """The shape of a written answer. At least one source, and only numbers of facts that exist.

    The model fills these in alphabetical order. The letters make it look for evidence before it answers.
    """
    sources = {"type": "array", "minItems": 1, "items": {"type": "integer", "enum": list(range(1, fact_count + 1))}}
    fields = {"a_quote": {"type": "string"}, "b_found": {"type": "boolean"}, "c_answer": {"type": "string"}, "d_sources": sources}
    return {"type": "object", "properties": fields, "required": list(fields)}


WRITING_RULES = """You answer a question using only the numbered evidence. Reply in JSON on one line, without extra spaces.
a_quote: copy the few words from the evidence that directly answer the question, or "" if there are none.
b_found: true only if the evidence really answers the question, about the same supplier, item and topic that was asked. If the question assumes something the evidence does not show, use false.
c_answer: one short, complete sentence in plain English; two or three only if the question has several parts. Copy numbers exactly and write AED before money. Do not calculate.
d_sources: the number of the evidence you quoted. Add others only if the answer needs them."""

PICKING_RULES = """You are given a question and numbered facts. Reply with a list of the fact numbers that answer the question or a part of it, such as [1, 3]
Choose as few as needed. Leave out facts about other things.
If no fact answers the question, reply [0]"""
STATEMENT_RULES = "Does the evidence clearly state this? A plan, a rule or an amount due is not proof that it happened. Reply yes or no."
QUESTION_RULES = ("Does the evidence contain the answer to the question? Being about the same invoice, supplier or item is not enough. "
                  "Reply yes or no.")
# Signs that a question has several parts, so more than one tool may be needed.
SEVERAL_PARTS = re.compile(r"\b(and|or|than|compare|versus|vs|both|also|then|export|generate|create)\b|[,;]|[.?!]\s+\S", re.IGNORECASE)
# One lookup returns everything about an invoice, also compared with its contract. These words ask for something else as well.
BEYOND_ONE_INVOICE = re.compile(r"\b(export|excel|pdf|report|file|market|online|forecast|spend|spent|average|compare[ds]?|other)\b", re.IGNORECASE)
WHAT_WE_PAID = re.compile(r"\b(paid|pay|paying|average|spend|spent|buy|bought|compared|higher|above|normal|fair|overpay\w*)\b", re.IGNORECASE)
LIMIT_ASKED = re.compile(r"\b(allow\w*|most|max\w*|limit|cap|normal|fair|high|higher|above|over|compared|supposed|too)\b", re.IGNORECASE)
UNUSUAL = re.compile(r"\b(abnormal|unusual|anomal\w+|spikes?|outliers?|strange|odd|suspicious)\b", re.IGNORECASE)
# Asking for a file. A PDF about a question holds the answer to that question; the executive report is for the general picture.
FILE_REQUEST = re.compile(r"\b(export|generat|creat|mak|produc|sav|download|prepar|convert|put|turn|send|give|want|need|print|"
                          r"get|writ|build|draft|show|compil|like|run)", re.IGNORECASE)
STARTS_WITH_FILE = re.compile(r"^\W*(?:a |an |the )?(?:pdf|report)\b", re.IGNORECASE)  # 'report on Blue Dune invoices'

EXCEL_WORDS = re.compile(r"\b(excel|xlsx|workbook|spreadsheet)\b", re.IGNORECASE)
EXECUTIVE = re.compile(r"\b(executive|brief|overview|dashboard|standard|full|complete|whole|general|monthly)\b", re.IGNORECASE)
NOT_A_SUBJECT = {"pdf", "report", "reports", "file", "document", "please", "pls", "can", "could", "would", "you", "for", "with",
                 "the", "and", "that", "this", "these", "into", "about", "boss", "manager", "team", "management", "containing",
                 "showing", "shows", "show", "shown", "details", "detail", "copy", "version", "one", "new", "simple", "short",
                 "nice", "proper", "our", "out", "from", "all", "everything", "where", "what", "which", "also", "them", "those",
                 "does", "did", "was", "quick", "detailed", "like", "would", "need", "want", "get"}


# The words that ask for the file, so the rest can be answered as a normal question.
_ASK_FOR_FILE = re.compile(
    r"^\s*(?:(?:please|pls|kindly|hey|hi),?\s+)?"
    r"(?:(?:can|could|would|will)\s+(?:you|u|i|we)\s+(?:please\s+)?|i\s+(?:would like|'d like|want|need)\s+(?:to\s+(?:get|have|see)\s+)?"
    r"|we\s+need\s+)?"
    r"(?:(?:make|create|generate|produce|prepare|give|send|export|get|write|build|draft|show|compile|do|run|have)(?:\s+(?:me|us))?\s+)?"
    r"(?:(?:a|an|the)\s+)?(?:(?:new|short|simple|nice|quick|detailed|full)\s+)?(?:pdf\s+)?(?:report|file|document|pdf)"
    r"(?:\s+(?:in|as)\s+(?:a\s+)?pdf)?"
    r"(?:\s+(?:of|about|on|for|showing|that shows|which shows|containing|with|where|listing|covering|explaining|"
    r"that explains|regarding|into))?\s+", re.IGNORECASE)
_FILE_AT_END = re.compile(r"[,;]?\s*(?:and )?(?:(?:put|export|save|turn|send|give)(?: it| that| them| this)?(?: me)? )?"
                          r"(?:in|into|as|to) (?:a )?pdf(?: report| file| form| format)?|\s+(?:pls|please|thanks)$", re.IGNORECASE)
# 'put that in a pdf': the previous answer, as it is.
PREVIOUS_IN_PDF = re.compile(r"^\W*(?:\w+ ){0,3}(?:that|this|it|above|the answer|the last one|those|them)\b.{0,20}\bpdf\b"
                             r"|^\W*pdf (?:of )?(?:that|this|it)\W*$", re.IGNORECASE)


# 'with graphs': every PDF has charts already, so this is not part of the question.
_CHARTS = re.compile(r"\s*\b(?:(?:with|including|incl|plus|and|showing|containing)\s+)?(?:some |the |a few |lots of )?(?:graphs?|charts?|"
                     r"visuals?|visuali[sz]ations?|diagrams?|plots?)\b(?:\s+(?:of|showing|for|on|about)\b)?", re.IGNORECASE)
_ASKING = re.compile(r"\b(spend|spent|spending|cost|costs|paid|pay|price|prices|how|what|which|who|when|total|forecast|audit|problems?|"
                     r"compar\w*|vs|top|invoices?|overcharg\w*|trends?|compliance)\b|\d", re.IGNORECASE)


def without_file_request(question: str) -> str:
    """'Make a PDF of how much we spent with Acme in Q3' -> 'how much we spent with Acme in Q3'.

    A bare subject, as in 'a pdf report on acme with graphs', becomes a question about spend and problems.
    """
    rest = _FILE_AT_END.sub("", _ASK_FOR_FILE.sub("", question, count=1))
    rest = re.sub(r"\s{2,}", " ", _CHARTS.sub("", rest)).strip(" ,.")
    if rest and len(rest.split()) <= 6 and not _ASKING.search(rest) and rest.lower() not in NOT_A_SUBJECT:
        return f"What did we spend on {rest}, and what problems did the invoices have?"
    return rest if len(rest.split()) >= 2 else question


def wants_answer_pdf(question: str) -> bool:
    """'Make a PDF of what we spent with Acme in Q3': a PDF of this answer. 'Make a PDF report': the executive report."""
    asked_pdf = re.search(r"\bpdf\b", question, re.IGNORECASE) or (
        re.search(r"\breport\b", question, re.IGNORECASE) and not EXCEL_WORDS.search(question))
    if not (asked_pdf and (FILE_REQUEST.search(question) or STARTS_WITH_FILE.search(question))) or EXECUTIVE.search(question):
        return False
    words = [w for w in re.findall(r"[a-z0-9]+", question.lower())
             if len(w) > 2 and w not in NOT_A_SUBJECT and not FILE_REQUEST.match(w) and not w.isdigit()]
    return bool(words)


FILLER = {"what", "which", "when", "does", "have", "much", "many", "were", "with", "from", "that", "this", "there", "their"}


@dataclass(frozen=True)
class Step:
    tool: str
    arguments: dict
    outcome: str
    seconds: float
    files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Answer:
    text: str
    answered: bool
    facts: list[Fact] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    stopped_by: str = "finished"
    seconds: float = 0.0
    understood: str = ""  # the clear question that was answered, if the message had to be reworded
    learned: bool = False  # understood the way the person taught, liked or corrected before

    @property
    def files(self) -> list[Path]:
        return [path for step in self.steps for path in step.files]

    @property
    def citations(self) -> list[str]:
        return list(dict.fromkeys(re.findall(r"\[[^\]]+\]", self.text)))


def unsupported_numbers(answer: str, evidence: str) -> set[str]:
    """Numbers in the answer that are neither in the evidence nor a rounding of one that is."""
    known = numbers_in(evidence)
    rounded = " ".join(f"{float(n):.{places}f}" for n in known if "." in n for places in (0, 1))
    return numbers_in(answer) - known - numbers_in(rounded)


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _used(draft: dict, facts: list[Fact]) -> list[Fact]:
    return [facts[n - 1] for n in dict.fromkeys(draft["sources"]) if 1 <= n <= len(facts)]


def _supporting(answer: str, question: str, used: list[Fact]) -> list[Fact]:
    """Of the facts the model names, only those that contain a number it quotes (if it quotes any)."""
    quoted = numbers_in(answer) - numbers_in(question)
    return [fact for fact in used if quoted & numbers_in(fact.text)] or used


def find_problem(draft: dict, question: str, facts: list[Fact]) -> str:
    """Why this draft cannot be shown, or '' if it is fine. Only the facts it cites count as evidence."""
    used = _used(draft, facts)
    if not used:
        return "No valid source numbers were given."
    evidence = "\n".join(fact.text for fact in used)
    if not _plain(draft["quote"]) or _plain(draft["quote"])[:60] not in _plain(evidence):
        return "The quote is not in the sources you named."
    wrong = unsupported_numbers(draft["answer"], f"{evidence} {question}")
    return f"These numbers are not in the sources you named: {', '.join(sorted(wrong))}." if wrong else ""


class Assistant:
    def __init__(self, toolbox: Toolbox | None = None, client: ollama.Client | None = None,
                 memory: Memory | None = None) -> None:
        """Without `memory` nothing is learned or remembered, so exams always test the same assistant."""
        self.tools = toolbox or Toolbox()
        self.memory = memory
        self._recalled = False
        self._client = client or ollama.Client(host=llm_server.ensure_running(), timeout=240)
        self._system = self._system_prompt()
        self._rewording_rules = understanding.rules(self.tools.catalogue)
        self._one_at_a_time = Lock()  # two browser tabs share one assistant
        self._answer_pdf = False  # the question asks for a PDF of its own answer

    def warm_up(self) -> None:
        """Load the model and let it read the long instructions once; later questions reuse that."""
        with ThreadPoolExecutor(1) as pool:  # the search models and the forecast get ready at the same time
            pool.submit(self._run_tool, "spend_forecast", {})
            pool.submit(self._run_tool, "hybrid_doc_search", {"query": "payment terms"})
            self._understand("hello", [])
            self._plan([{"role": "system", "content": self._system}, {"role": "user", "content": "Hello"}])
            self._pick("What is the total?", [Fact("The total is 5.")])
            self._write("What is the total?", [Fact("The total is 5.")], "")

    def _understand(self, message: str, history: list[tuple[str, str]]) -> str | None:
        """The message as one clear question, a SMALL_TALK key, or None if it could not be understood."""
        catalogue = self.tools.catalogue
        if self.memory:
            if known := self.memory.recall(message):
                self._recalled = True
                return known
            if (taught := self.memory.with_words(message)) != message:
                self._recalled, message = True, taught
        message = understanding.full_invoice_numbers(message.translate(understanding.ARABIC_DIGITS).strip(), catalogue)
        if understanding.is_tidy(message, catalogue, bool(history)):
            return message
        if history and (choice := understanding.answer_to_choice(message, *history[-1], catalogue)):
            return choice
        earlier = "".join(f"Person: {asked}\nAssistant: {re.sub(r'\[[^\]]*\]', '', answer)[:600]}\n" for asked, answer in history[-2:])
        content = (f"Conversation so far:\n{earlier}\n" if earlier else "") + f"Message: {message}"
        reply = self._client.chat(model=MODEL, keep_alive="30m", options={**OPTIONS, "num_predict": 90}, messages=[
            {"role": "system", "content": self._rewording_rules}, {"role": "user", "content": content}])
        line = (reply.message.content or "").strip().split("\n")[0].removeprefix("->").strip()
        if line == "HELP" and understanding.IMPROVE.search(message):
            return understanding.IMPROVE_QUESTION
        if line in understanding.SMALL_TALK:
            only_talk = len(message.split()) <= 12 and not numbers_in(message) and not self._names_something(message) and (
                line == "HELP" or not understanding.REAL_QUESTION.search(message))
            return line if only_talk else message
        line = understanding.full_invoice_numbers(line, catalogue)
        if history:
            line = understanding.with_latest_period(line, message, history[-1][0], catalogue)
        if line.strip(".") in ("", "OK") or understanding.problem_with(line, message, earlier, catalogue):
            # English is still worth trying as it was typed. In another language the tools could miss a name unnoticed.
            return message if message.isascii() else None
        return line

    def _plan(self, messages: list) -> list[tuple[str, dict]]:
        """As _plan_once, tried a second time if the model wrote a broken tool call."""
        try:
            return self._plan_once(messages)
        except ollama.ResponseError as error:
            if "tool call" not in str(error):
                raise
            return self._plan_once(messages)

    def _plan_once(self, messages: list) -> list[tuple[str, dict]]:
        """The tools the model wants next. Empty means it has finished.

        Writing is slow on a laptop. As soon as the model starts a sentence instead of
        choosing a tool, it is stopped, because that sentence would never be used.
        """
        calls: list[tuple[str, dict]] = []
        stream = self._client.chat(model=MODEL, messages=messages, tools=TOOL_SPECS, keep_alive="30m", stream=True,
                                   options={**OPTIONS, "num_predict": 250})
        for part in stream:
            calls += [(c.function.name, dict(c.function.arguments or {})) for c in part.message.tool_calls or []]
            if (part.message.content or "").strip() and not calls:
                break
        stream.close()
        return calls

    def _pick(self, question: str, facts: list[Fact]) -> set[int]:
        """Positions of the facts that help to answer the question. Costs only a few words of writing."""
        listed = "\n".join(f"{n}. {fact.text[:PICK_PREVIEW]}" for n, fact in enumerate(facts, 1))
        allowed = {"type": "array", "items": {"type": "integer", "enum": list(range(len(facts) + 1))}}
        reply = self._client.chat(model=MODEL, keep_alive="30m", format=allowed, options={**OPTIONS, "num_predict": 40}, messages=[
            {"role": "system", "content": PICKING_RULES}, {"role": "user", "content": f"Facts:\n{listed}\n\nQuestion: {question}"}])
        picked = {int(n) - 1 for n in re.findall(r"\d+", reply.message.content or "") if 1 <= int(n) <= len(facts)}
        # Safety net: a fact that shares two or more words with the question that no picked fact has was overlooked.
        if picked:
            asked = {w for w in words_in(question) - FILLER if len(w) > 3} - set().union(*(words_in(facts[n].text) for n in picked))
            picked |= {n for n, fact in enumerate(facts) if fact.optional and len(asked & words_in(fact.text)) >= 2}
        return picked

    def _system_prompt(self) -> str:
        c = self.tools.catalogue
        names = [vendor[0] for vendor in c.vendors.values()]
        return f"""You choose tools to answer procurement questions. Never answer from memory and never calculate.
Call the tools you need. A question with several parts may need several tools.
When the tools have covered every part of the question, reply only: DONE
Invoices run from {c.first_day} to {c.last_day}. Treat {c.last_day} as today.
Suppliers (use these exact names in SQL): {'; '.join(names)}
Categories: {'; '.join(c.categories)}
Items: {'; '.join(f'{i.sku} {i.description}' for i in c.items)}
SQL views (SQLite, dates are 'YYYY-MM-DD' text, money is AED):
v_invoices(invoice_number, vendor, category, invoice_date, due_date, net_days, subtotal_aed, vat_aed, total_aed, file, page)
v_line_items(invoice_number, vendor, category, invoice_date, line_no, sku, description, site, quantity, unit_price_aed, amount_aed, file, page)
v_contracts(reference, vendor, category, start_date, end_date, net_days, price_cap_pct, delivery_days, late_credit_pct)
v_contract_prices(reference, vendor, sku, description, contract_price_aed)
One invoice can list the same SKU on several lines, so use SUM(quantity) for units. Never join views.
Example: SELECT invoice_number, total_aed FROM v_invoices WHERE vendor = '{names[0]}' ORDER BY total_aed DESC LIMIT 1"""

    # --- Using tools ------------------------------------------------------------------------

    def _run_tool(self, name: str, arguments: dict) -> ToolResult:
        """Run one tool. Every failure becomes a note that the model can react to."""
        function = self.tools.functions.get(name)
        if function is None:
            return ToolResult(note=f"There is no tool called {name}.")
        cleaned = {key: value for key, value in arguments.items() if value not in (None, "", "null", "None")
                   and not (key in FILTERS and NO_FILTER.fullmatch(str(value).strip()))}
        pool = ThreadPoolExecutor(1)
        try:
            return pool.submit(function, **cleaned).result(timeout=TOOL_TIMEOUT)
        except FutureTimeout:
            return ToolResult(note=f"{name} took too long and was stopped.")
        except NotFound as error:
            return ToolResult(note=str(error) if str(error).startswith("Which ") else f"Not found: {error}.")
        except Exception as error:  # a broken tool must not break the conversation
            return ToolResult(note=f"{name} failed: {error}")
        finally:
            pool.shutdown(wait=False)

    def _confirms(self, rules: str, facts: list[Fact], claim: str) -> bool:
        """A yes or no from the model. It caught 'AED 19,151.38 has already been paid' when only an amount due was known."""
        evidence = "\n".join(fact.text for fact in facts)
        reply = self._client.chat(model=MODEL, keep_alive="30m", format={"type": "string", "enum": ["yes", "no"]},
                                  options={**OPTIONS, "num_predict": 5}, messages=[
            {"role": "system", "content": rules}, {"role": "user", "content": f"Evidence:\n{evidence}\n\n{claim}"}])
        return "yes" in (reply.message.content or "").lower()

    def _collect(self, question: str, progress: Callable[[str], None]) -> tuple[list[Fact], list[str], list[Step], str]:
        """The tools' facts, plus the difference when the question compares two totals."""
        facts, notes, steps, stopped_by = self._gather(question, progress)
        totals = [s.arguments for s in steps if s.tool == "purchase_totals" and not s.arguments.get("rank_by")
                  and not s.outcome.startswith("There are no")]
        if COMPARISON.search(question) and len(totals) == 2 and totals[0] != totals[1]:
            started = time.monotonic()
            if found := self.tools.difference(*totals):
                facts.append(found)
                steps.append(Step("difference", {"first": totals[0], "second": totals[1]}, "1 facts", time.monotonic() - started))
        return facts, notes, steps, stopped_by

    def _gather(self, question: str, progress: Callable[[str], None]) -> tuple[list[Fact], list[str], list[Step], str]:
        messages: list = [{"role": "system", "content": self._system}, {"role": "user", "content": question}]
        facts: list[Fact] = []
        notes: list[str] = []
        steps: list[Step] = []
        done: set[str] = set()
        started = time.monotonic()
        for _ in range(MAX_STEPS):
            if time.monotonic() - started > MAX_SECONDS:
                return facts, notes, steps, "time limit"
            progress("Choosing where to look")
            calls = self._plan(messages)
            if not calls and steps:
                return facts, notes, steps, "finished"
            if not calls:  # the model tried to answer from memory, so look in the documents instead
                calls = [("hybrid_doc_search", {"query": question})]
            messages.append({"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": name, "arguments": arguments}} for name, arguments in calls]})
            repeated = 0
            for name, arguments in calls:
                if name == "create_report" and self._answer_pdf and "excel" not in str(arguments.get("format", "")).lower():
                    messages.append({"role": "tool", "tool_name": name, "content": "The PDF is made from your answer at the end. "
                                     "Use the other tools to answer the question."})
                    continue
                name, arguments = self._repair(name, arguments, question, facts)
                key = name + json.dumps(arguments, sort_keys=True, default=str)
                if key in done:
                    repeated += 1
                    content = "You already made this exact call. Use its result."
                else:
                    done.add(key)
                    progress(f"Using {name.replace('_', ' ')}")
                    tool_started = time.monotonic()
                    result = self._run_tool(name, arguments)
                    if name == "hybrid_doc_search" and not result.facts and arguments.get("query") != question:
                        # The user's own words often match a clause better than the model's short version.
                        result = self._run_tool(name, {**arguments, "query": question})
                    facts += [fact for fact in result.facts if fact not in facts]
                    notes += [result.note] if result.note else []
                    content = "\n".join(fact.text for fact in result.facts) or result.note
                    steps.append(Step(name, arguments, result.note or f"{len(result.facts)} facts",
                                      time.monotonic() - tool_started, result.files))
                    if name == "invoice_lookup" and result.facts and len(set(find_identifiers(question))) == 1 and not (
                            BEYOND_ONE_INVOICE.search(question)):
                        return facts, notes, steps, "finished"
                messages.append({"role": "tool", "tool_name": name, "content": content[:TOOL_PREVIEW]})
            if repeated == len(calls):
                return facts, notes, steps, "repeated calls"
            if facts and not notes and all(fact.complete for fact in facts) and not SEVERAL_PARTS.search(question):
                return facts, notes, steps, "finished"  # a one-part question with a finished answer needs no more tools
        return facts, notes, steps, "step limit"

    def _names_something(self, message: str) -> bool:
        """'can acme raise its prices?' names a supplier, so it is a question, not small talk or a request for help."""
        c = self.tools.catalogue
        return bool(find_identifiers(message) or self._item_named(message)
                    or any(c.names_vendor(message, names[0]) for names in c.vendors.values())
                    or any(self._names_category(message, category) for category in c.categories))

    def _item_named(self, question: str) -> str | None:
        """The one item the question names by a word no other item, supplier or category uses, such as 'monitors'."""
        def stems(text: str) -> set[str]:
            return {w[:-1] if w.endswith("s") and not w.endswith("ss") else w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 3}
        c = self.tools.catalogue
        taken = stems(" ".join([*c.categories, *(n for names in c.vendors.values() for n in names)]))
        owners: dict[str, set[str]] = {}
        for item in c.items:
            for word in stems(item.description) - taken:
                owners.setdefault(word, set()).add(item.sku)
        named = {next(iter(skus)) for word, skus in owners.items() if len(skus) == 1 and word in stems(question)}
        return next(iter(named)) if len(named) == 1 else None

    def _repair(self, name: str, arguments: dict, question: str, facts: list[Fact]) -> tuple[str, dict]:
        """Slips a small model makes: a supplier nobody mentioned, wrong dates, a wrong or missing list, a missed 'what if'."""
        fixed = {key: value for key, value in arguments.items() if not (key in FILTERS and NO_FILTER.fullmatch(str(value).strip()))}
        known = " ".join([question, *(fact.text for fact in facts)])
        if fixed.get("vendor") and not find_identifiers(question) and not self.tools.catalogue.names_vendor(
                known, str(fixed["vendor"])):
            del fixed["vendor"]
        if fixed.get("category") and not self._names_category(known, str(fixed["category"])):
            del fixed["category"]  # the model once added 'Cleaning' to a question about Acme
        asked = RANK_QUESTION.search(question)
        if fixed.get("rank_by") and asked:
            fixed["rank_by"] = "item" if asked[1].lower() == "product" else asked[1].lower()
        if name in PERIOD_TOOLS and (period := self.tools.catalogue.period_in(question)):
            fixed["period"] = period
        if name == "purchase_totals":
            if str(fixed.get("rank_by")).lower() not in GROUPS:
                fixed.pop("rank_by", None)
                wanted = next((what for words, what, unless in LISTS if words.search(question) and not fixed.get(unless)), None)
                fixed |= {"rank_by": wanted} if wanted else {}
            if fixed.get("rank_by") and LOWEST.search(question):
                fixed["lowest_first"] = True
            if fixed.get("rank_by") == "item" and BY_PRICE.search(question):
                fixed["rank_measure"] = "price"
            if str(fixed.get("rank_by")).lower() == "invoice" and AVERAGE.search(question):
                del fixed["rank_by"]
            if fixed.get("rank_by") and (number := HOW_MANY.search(question)):
                count = (number[1] or number[2]).lower()
                fixed["limit"] = max(1, NUMBER_WORDS.get(count) or int(count))
            if fixed.get("vendor") and KEEPS_TO_IT.search(question) and not SEVERAL_PARTS.search(question):
                return "compliance_auditor", {key: value for key, value in fixed.items() if key in ("vendor", "period")}
        if name == "compliance_auditor" and UNUSUAL.search(question):
            kind = {"kind": "price spike"} if re.search(r"\bprices?\b", question, re.IGNORECASE) else {}
            return "anomaly_scan", {key: value for key, value in fixed.items() if key in ("vendor", "period")} | kind
        if name == "relational_sql_query" and LISTS[0][0].search(question) and not find_identifiers(question):
            named = [names[0] for names in self.tools.catalogue.vendors.values() if self.tools.catalogue.names_vendor(question, names[0])]
            if len(named) <= 1:
                return "purchase_totals", {"rank_by": "item", "period": self.tools.catalogue.period_in(question),
                                           "vendor": named[0] if named else None}
        if name == "what_if" and not any(fixed.get(k) for k in ("vendor", "item", "category")):
            named = [names[0] for names in self.tools.catalogue.vendors.values()
                     if re.search(rf"\b{re.escape(names[0].split()[0])}\b", question, re.IGNORECASE)]
            if len(named) == 1:
                fixed = {**fixed, "vendor": named[0]}
        if (asked := COUNT_NAMES.search(question)) and name in ("relational_sql_query", "hybrid_doc_search"):
            noun = re.search(r"suppliers|vendors|categories|items|products", asked[0], re.IGNORECASE)[0].lower()
            group = {"suppliers": "supplier", "vendors": "supplier", "categories": "category"}.get(noun, "item")
            period = self.tools.catalogue.period_in(question)
            return "purchase_totals", {"rank_by": group, "limit": 30, **({"period": period} if period else {})}
        if name == "contract_terms" and OTHER_CLAUSES.search(question):  # e.g. a notice period: read the contract text
            return "hybrid_doc_search", {"query": question, **({"vendor": fixed["vendor"]} if fixed.get("vendor") else {})}
        if (name in ("hybrid_doc_search", "relational_sql_query", "contract_terms") and (WHO_SELLS.search(question) or (
                name == "contract_terms" and CONTRACT_PRICE.search(question) and not LIMIT_WORDS.search(question))) and (sku := self._item_named(question))):
            return "purchase_totals", {"item": sku}  # the purchases of the item name its seller and its agreed price
        if name == "purchase_totals" and not fixed.get("item") and not fixed.get("rank_by") and (sku := self._item_named(question)):
            fixed = {k: v for k, v in fixed.items() if k != "category"} | {"item": sku}  # 'monitors' is an item, not IT Equipment
        if name == "what_if" and not re.search(r"\d", question) and PRICE_CHANGE.search(question):
            # 'is the price of gloves going up' asks about the past: a price history, not a made-up percentage
            return "purchase_totals", {k: v for k, v in fixed.items() if k in ("item", "vendor", "category")}
        if name in ("hybrid_doc_search", "relational_sql_query") and CONTRACT_TERMS.search(question) and not re.search(
                r"\b(item|unit price|contract price|annex)\b", question, re.IGNORECASE):
            named = [names[0] for names in self.tools.catalogue.vendors.values()
                     if self.tools.catalogue.names_vendor(question, names[0])]
            if len(named) == 1 and not self.tools.catalogue.unknown_names(question):  # one real supplier, nobody unknown
                return "contract_terms", {"vendor": named[0]}
        own_change = name == "what_if" and any(fixed.get(k) for k in ("price_change_pct", "quantity_change_pct"))
        if (SAVINGS_ASK.search(question) and SAVINGS_FUTURE.search(question) and not own_change
                and name not in ("savings_forecast", "create_report", "invoice_lookup")):
            period = self.tools.catalogue.period_in(question)
            item = fixed.get("item") if name == "compare_market_price" else None
            return "savings_forecast", {key: value for key, value in (("period", period), ("item", item)) if value}
        if CONTINUING_PROBLEMS.search(question) and name in ("spend_forecast", "what_if", "hybrid_doc_search", "purchase_totals",
                                                               "relational_sql_query", "recommendations"):
            return "problem_forecast", {"period": self.tools.catalogue.period_in(question)}
        if (understanding.IMPROVE.search(question) and name not in ("recommendations", "create_report", "what_if", "invoice_lookup")
                and not WHAT_IF.search(question) and not fixed.get("vendor") and not fixed.get("item")):
            return "recommendations", {"period": self.tools.catalogue.period_in(question)}
        if (name in ("purchase_totals", "hybrid_doc_search", "relational_sql_query") and FUTURE_ASK.search(question)
                and not fixed.get("vendor") and not fixed.get("item") and (period := self.tools.catalogue.period_in(question))):
            try:
                reaches_future = self.tools.catalogue.future_period(period)[1] > self.tools.catalogue.last_day
            except NotFound:
                reaches_future = False
            if reaches_future:
                return "spend_forecast", {"period": period, "category": fixed.get("category")}
        change = WHAT_IF.search(question)
        if name == "spend_forecast" and change:
            size = float(change[1]) * (-1 if FALLING.search(question) else 1)
            about_price = re.search(r"\b(price|cost|charge|expensive|cheaper)", question, re.IGNORECASE)
            return "what_if", {"category": fixed.get("category"), "price_change_pct" if about_price else "quantity_change_pct": size}
        return name, fixed

    @staticmethod
    def _names_category(text: str, category: str) -> bool:
        """Does the text mention this category? 'IT' must be written as IT, because 'it' is a common word."""
        if category.strip().lower().startswith("it"):
            return bool(re.search(r"\bIT\b|\bit equipment\b|\b(laptops?|monitors?|toners?|keyboards?|computers?)\b", text))
        wanted = words_in(category) - {"equipment", "supplie", "product"}
        return bool(wanted & words_in(text)) or not wanted

    def _missing_reports(self, question: str, facts: list[Fact], notes: list[str], steps: list[Step]) -> None:
        """If a file was asked for and the model forgot to create it, create it now."""
        if not re.search(r"\b(export|generat|creat|mak|produc|sav|download|prepar|convert|put|turn|send|give|want|need)", question, re.IGNORECASE):
            return
        made = {path.suffix for step in steps for path in step.files}
        period = next((step.arguments["period"] for step in steps if step.arguments.get("period")), None)
        excel = r"\b(excel|xlsx|workbook|spreadsheet)\b"
        pdf = r"\bpdf\b" if re.search(excel, question, re.IGNORECASE) else r"\b(pdf|report)\b"
        for kind, suffix, words in (("excel", ".xlsx", excel), ("pdf", ".pdf", pdf)):
            if kind == "pdf" and self._answer_pdf:
                continue
            if suffix not in made and re.search(words, question, re.IGNORECASE):
                started, arguments = time.monotonic(), {"format": kind, "period": period}
                result = self._run_tool("create_report", arguments)
                facts += result.facts
                notes += [result.note] if result.note else []
                steps.append(Step("create_report", arguments, result.note or "created automatically",
                                  time.monotonic() - started, result.files))

    # --- Writing and checking the answer -----------------------------------------------------

    def _write(self, question: str, facts: list[Fact], feedback: str) -> dict:
        evidence = "\n\n".join(f"[{number}] {fact.text}" for number, fact in enumerate(facts, 1))
        prompt = f"""Question: {question}

Evidence:
{evidence}{feedback}"""
        stream = self._client.chat(model=MODEL, format=_answer_schema(len(facts)), keep_alive="30m", stream=True, messages=[
            {"role": "system", "content": WRITING_RULES}, {"role": "user", "content": prompt}],
            options={**OPTIONS, "num_predict": 400})
        text = ""
        for part in stream:
            text += part.message.content or ""
            if re.search(r'"b_found":\s*false', text):  # nothing after this will be used
                stream.close()
                return {"quote": "", "found": False, "answer": "", "sources": []}
        try:
            return {key.split("_", 1)[-1]: value for key, value in json.loads(text).items()}
        except json.JSONDecodeError:
            return {"quote": "", "found": True, "answer": "", "sources": []}  # rejected below, then tried again

    def _answer_from_reading(self, question: str, facts: list[Fact], notes: list[str]) -> tuple[str, bool]:
        """For document text, database rows and web pages: the model writes, code checks."""
        if not facts:
            if which := next((note for note in notes if note.startswith("Which ")), ""):
                return which, False  # a question back is more useful than a refusal
            return " ".join([NOT_FOUND, *dict.fromkeys(filter(None, notes))][:3]), False
        from_web = any(source.startswith("[http") for fact in facts for source in fact.sources)
        unknown = [] if from_web else self.tools.catalogue.unknown_names(question)
        if unknown:
            return f"{NOT_FOUND} Our records do not mention {', '.join(unknown)}.", False
        facts, feedback = facts[:MAX_FACTS], ""
        for _ in range(2):
            draft = self._write(question, facts, feedback)
            if not draft["found"]:
                return f"{NOT_FOUND} I looked at related pages, but none of them contain the answer.", False
            problem = find_problem(draft, question, facts)
            if not problem and not self._confirms(STATEMENT_RULES, _used(draft, facts), f"Statement: {draft['answer']}"):
                return f"{NOT_FOUND} I found related pages, but they do not clearly say it.", False
            if not problem:
                sources = dict.fromkeys(source for fact in _supporting(draft["answer"], question, _used(draft, facts)) for source in fact.sources)
                text = re.sub(r"\s*\[\d+(?:,\s*\d+)*\]", "", draft["answer"]).strip()
                return f"{text} {' '.join(sources)}", True
            feedback = f"\nYour last try was rejected: {problem} Use only the evidence, or set found to false."
        return f"{NOT_FOUND} My draft did not match the evidence, so I am not showing it.", False

    def _compose(self, question: str, facts: list[Fact], notes: list[str], steps: list[Step]) -> tuple[str, bool]:
        """Audits, forecasts and comparisons are already exact sentences, so they are shown unchanged.

        First the model says which facts answer the question. If none of the finished ones
        do, the wrong tool was used, so the documents are read instead.
        """
        files = [fact for fact in facts if fact.about_file]
        # A month-by-month price list is only useful when the question is about change.
        exact = [fact for fact in facts if fact.complete and not fact.about_file
                 and (" by month, before VAT: " not in fact.text or PRICE_CHANGE.search(question))]
        to_read = [fact for fact in facts if not fact.complete]
        if exact:
            judged = [*exact, *to_read][:MAX_FACTS]
            item_price = CONTRACT_PRICE.search(question) and not LIMIT_WORDS.search(question)
            terms = set() if item_price or ASSUMES.search(question) or OTHER_CLAUSES.search(question) else {prefix for words, prefix in TERM_KINDS if words.search(question)}
            if terms and any(fact.text.startswith(tuple(p for _, p in TERM_KINDS)) for fact in judged):
                picked = {fact for fact in judged if fact.text.startswith(tuple(terms))}  # read from the contract records
            else:
                picked = {judged[n] for n in self._pick(question, judged)}
                details = [fact for fact in judged if fact in picked and fact.optional]
                if details and len(details) == len(picked) and not self._confirms(QUESTION_RULES, details, f"Question: {question}"):
                    picked = set()
            if SHARE.search(question) and not ASSUMES.search(question):
                picked |= {fact for fact in judged if "of all spend in the same period" in fact.text}
            if picked and PRICE_LIMIT.search(question):  # 'what should it cost?' needs the agreed price next to the paid one
                picked |= {fact for fact in judged if fact.text.startswith("The contract price of")}
            if not ASSUMES.search(question):
                picked |= {fact for fact in judged if (" by month, before VAT" in fact.text and PRICE_CHANGE.search(question))
                           or (fact.text.startswith("The contract price of") and CONTRACT_PRICE.search(question))
                           or (fact.text.startswith("Price limit for") and CONTRACT_PRICE.search(question) and LIMIT_ASKED.search(question))}
                if CONTRACT_PRICE.search(question) and not WHAT_WE_PAID.search(question):  # only the agreed price was asked for
                    agreed = {fact for fact in picked if not fact.text.startswith("Average price of") and fact.optional}
                    if any(fact.text.startswith("The contract price of") for fact in agreed):
                        exact, picked = [fact for fact in exact if fact in agreed], agreed
            if SAVINGS_ASK.search(question):  # the two forecasts are the answer to a savings question
                picked |= {fact for fact in judged if fact.text.startswith(("Keep buying as now", "Paying no more than"))}
            if not FORECAST_WORDS.search(question) and any(OUT_OF_REACH.match(fact.text) for fact in exact):
                picked = set()  # nobody asked for a forecast: 'confirm our 2027 budget' is not answered with one
            elif not picked and any(OUT_OF_REACH.match(fact.text) for fact in exact):  # the answer is that it cannot be done
                picked = set(exact)
            if picked & set(exact):
                exact = [fact for fact in exact if fact in picked or not fact.optional]
                to_read = [fact for fact in to_read if fact in picked]
            else:
                exact = []
                if not to_read and not files:
                    started, arguments = time.monotonic(), {"query": question}
                    found = self._run_tool("hybrid_doc_search", arguments)
                    to_read, notes = found.facts, [found.note]
                    facts += found.facts  # so the answer lists the evidence it really used
                    steps.append(Step("hybrid_doc_search", arguments, found.note or f"{len(found.facts)} facts, because the "
                                      "first tool did not answer the question", time.monotonic() - started))
        # Two calls can give the same fact with a slightly different label. One is enough.
        exact = [fact for n, fact in enumerate(exact) if not any(
            fact.text[:25] == earlier.text[:25] and numbers_in(fact.text) <= numbers_in(earlier.text) for earlier in exact[:n])]
        lines = [f"- {fact.shown or fact.text} {' '.join(fact.sources)}".rstrip() for fact in exact]
        if to_read or not (exact or files):
            text, answered = self._answer_from_reading(question, to_read, notes)
            if not (exact or files):
                return text, answered
            lines += [f"- {text}"] if answered else []
        return "\n".join([*lines, *(f"- {fact.text}" for fact in files)]), True

    def _pdf_of_answer(self, question: str, typed: str, text: str, answered: bool, facts: list[Fact], steps: list[Step]) -> str:
        """Put the checked answer, every fact behind it and the tools used into a PDF. No answer, no PDF."""
        if not answered:
            return f"{text}\n\nNo PDF was made, because there is no answer to put in it."
        started = time.monotonic()
        path = self.tools.answer_report(
            toolbox_module.REPORTS_DIR / file_name(question), question, typed, text,
            [Evidence(fact.text, fact.sources) for fact in facts if not fact.about_file],
            [Lookup(step.tool, step.arguments, step.outcome, step.seconds) for step in steps])
        steps.append(Step("create_report", {"format": "pdf", "about": "this question"}, "PDF of this answer",
                          time.monotonic() - started, (path,)))
        return f"{text}\n- PDF report of this answer saved as {path.name}."

    def _previous_in_pdf(self, message: str, previous: tuple[str, str], started: float) -> Answer:
        """'put that in a pdf': the last answer, unchanged, with the sources it already names."""
        asked, text = previous
        steps: list[Step] = []
        if not re.search(r"\[[^\]]+\]", text):
            return Answer("The last answer has no sources to put in a PDF. Ask the question again with the PDF in it.", False,
                          seconds=time.monotonic() - started)
        text = self._pdf_of_answer(asked, message, text, True, [], steps)
        return Answer(text.rsplit("\n", 1)[-1].removeprefix("- ").replace("this answer", "the last answer"), True, [], steps,
                      "finished", time.monotonic() - started)

    def ask(self, question: str, progress: Callable[[str], None] = lambda _: None,
            history: list[tuple[str, str]] | None = None) -> Answer:
        """Answer one message. `progress` is told what is happening, so a screen can show it.

        `history` holds earlier questions with their answers, so that "and in Q3?" can be understood.
        """
        with self._one_at_a_time:
            return self._ask(question, progress, history or [])

    def _cannot_teach(self, word: str) -> str:
        """Why this word may not get a new meaning, or ''. Amounts and real names must always mean what they say."""
        if re.search(r"\d", word):
            return (f'I can\'t give "{word}" a new meaning: it contains a number, and changing numbers would change '
                    f"amounts, dates and invoice numbers in your questions.")
        catalogue, plain = self.tools.catalogue, word.lower().strip()
        names = [n for group in catalogue.vendors.values() for n in group] + catalogue.categories
        names += [i.description for i in catalogue.items]
        clash = next((n for n in names if plain == n.lower() or plain == n.lower().split()[0]), None)
        if clash:
            return (f'I can\'t give "{word}" a new meaning: it already means {clash} in your documents, and changing it '
                    f"could mix up suppliers or items. Use another word for it.")
        return ""

    def _lesson(self, lesson: Lesson, started: float) -> Answer:
        memory = self.memory
        assert memory is not None
        if lesson.kind == "teach" and (refusal := self._cannot_teach(lesson.word)):
            return Answer(refusal, False, stopped_by="memory", seconds=time.monotonic() - started)
        if lesson.kind == "teach":
            memory.teach(lesson.word, lesson.meaning)
            text = f'Got it. From now on, when you say "{lesson.word}" I will read it as "{lesson.meaning}".'
        elif lesson.kind == "forget":
            text = (f'I have forgotten what "{lesson.word}" means.' if memory.forget_word(lesson.word)
                    else f'I had not learned a meaning for "{lesson.word}".')
        elif lesson.kind == "forget all":
            memory.forget_all()
            text = "I have forgotten everything I learned. Your saved conversations are kept."
        else:
            text = memory.summary()
        return Answer(text, True, stopped_by="memory", seconds=time.monotonic() - started)

    def _ask(self, message: str, progress: Callable[[str], None], history: list[tuple[str, str]]) -> Answer:
        started = time.monotonic()
        self._recalled = False
        if self.memory and (lesson := lesson_in(message)):
            return self._lesson(lesson, started)
        try:
            question = self._understand(message, history)
            if question is None or question in understanding.SMALL_TALK:
                return Answer(understanding.SMALL_TALK.get(question, understanding.NOT_UNDERSTOOD), question is not None,
                              stopped_by="no question to look up", seconds=time.monotonic() - started)
            if history and PREVIOUS_IN_PDF.search(message) and len(message.split()) <= 8:
                return self._previous_in_pdf(message, history[-1], started)
            # What was typed counts too: rewording once turned 'can i get a report about...' into 'What is the report on...'.
            self._answer_pdf = wants_answer_pdf(question) or (wants_answer_pdf(message) and not EXCEL_WORDS.search(question))
            asked = question
            if self._answer_pdf:  # answer the question as if no file had been asked for, then make the file
                content = without_file_request(question)
                if content == question:
                    content = without_file_request(message)
                clear = self._understand(content, history) if content != question else None
                asked = clear if clear and clear not in understanding.SMALL_TALK else content
            facts, notes, steps, stopped_by = self._collect(asked, progress)
            self._missing_reports(question, facts, notes, steps)
            progress("Checking the evidence and writing the answer")
            text, answered = self._compose(asked, facts, notes, steps)
            if self._answer_pdf:
                progress("Making the PDF")
                text = self._pdf_of_answer(asked, message, text, answered, facts, steps)
        except (ConnectionError, ollama.ResponseError) as error:
            return Answer(f"The local AI model is not available: {error}", False, stopped_by="model unavailable",
                          seconds=time.monotonic() - started)
        return Answer(text, answered, facts, steps, stopped_by, time.monotonic() - started,
                      understood=question if _plain(question) != _plain(message) else "", learned=self._recalled)


def main() -> None:
    started = time.monotonic()
    assistant = Assistant()
    assistant.warm_up()
    print(f"Ready after {time.monotonic() - started:.0f}s", flush=True)
    for question in sys.argv[1:]:
        answer = assistant.ask(question)
        print(f"\nQ: {question}\n{f'({answer.understood})' if answer.understood else ''}\n{answer.text}")
        for step in answer.steps:
            print(f"   > {step.tool} {step.arguments} -> {step.outcome} ({step.seconds:.1f}s)")
        print(f"   > {answer.seconds:.0f}s, {answer.stopped_by}, {'answered' if answer.answered else 'ABSTAINED'}",
              flush=True)


if __name__ == "__main__":
    main()
