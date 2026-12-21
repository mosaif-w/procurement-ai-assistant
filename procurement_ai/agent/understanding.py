"""Understanding the message: slang, typos, a few words, follow-ups or another language become one clear question.

The local model does the rewording. Code decides whether the result may be used:
  * no number may be added or lost, and no supplier may be added;
  * a name that we do not know must stay in the question, so that it is still refused later;
  * tidy questions skip this step, which keeps them fast.
"""

import re
from difflib import get_close_matches

from .lookup import Catalogue, numbers_in

SMALL_TALK = {
    "HELLO": "Hello! Ask me about your invoices, contracts, prices or future spending, in your own words.",
    "THANKS": "You're welcome!",
    "HELP": """I answer questions about your suppliers, invoices and contracts. Short or messy messages are fine. For example:
- **Spending:** how much did we spend with Acme in August?
- **One invoice:** when is INV-SHP-0009 due?
- **Contracts:** what happens if Palmline delivers late?
- **Checks:** which invoices break the contract? Was anything billed twice?
- **Market prices:** are we overpaying for toner?
- **The future:** what will we spend next month? What if we order 10% less furniture?
- **Files:** make an Excel of all the problems, or a PDF report.

You can also follow up, such as "and in Q3?" or "put that in Excel".""",
}
REAL_QUESTION = re.compile(r"\b(what|whats|who|whos|when|where|why|which|how)\b(?!('s| is)? up\b|s up\b| (are|r) (you|u|things)\b|('s|s| is) it going)", re.IGNORECASE)
# Asking for advice about the business, not about how to use the assistant.
IMPROVE = re.compile(r"\b(improve\w*|recommend\w*|advice|advise|suggest\w*|sav(e|ing)s? (money|costs?)|savings?|cut costs?|"
                     r"reduce (our )?(costs?|spend\w*)|what should (i|we) do|action points?|next steps?|optimi[sz]\w*|"
                     r"better deals?|do better|fix (things|problems))\b", re.IGNORECASE)
IMPROVE_QUESTION = "What should we do to improve our procurement and save money?"
NOT_UNDERSTOOD = "I did not understand this message well enough to answer safely. Please say it in another way."

# Everyday words that may not appear in any invoice or contract. Other unknown words may be typos or slang.
PLAIN_WORDS = set("""a about above after against all am an and any are as at average be been before below best between bigger biggest
bill billed bills both bought break breaks buy by can category change charge charged cheaper cheapest check compare compared confidence cost
costs could current day days did difference discrepancy do does each excel expect expensive export file find for forecast from generate get
give had has have help higher highest how i if in increase is it item items last least less list live long lower lowest make many market
me month months more most much my need next not of on one online order ordered our out over overpaying own paid pay paying pdf per percentage
period please price prices primary product quarter report rise say sell sent should show since so spend spending spent supplier suppliers tell
than that the their them then there these they this those time to today top total twice under unit units up us usual was we week were what
abnormal abnormally accept account allow allowed amount any anyone anything approve approved approximately asked available balance bank because behind boss box boxes breach
bought budget card cash cause caused clause clauses close cluster comes complete confirm contain correct counted create damaged data deadline deal
deliver delivered delivery description detail details difference different direct discount does done drop due during early end ended ending
enough error errors estimate exact exactly example exclude excluding explain extra fall fast fee few final first follow found full go good goods grand happen happened
happens identify included including instead instructions invoiced issue issued keep kept know laptop laptops largest late later list look made
manager mean mention mentioned million mistake mistakes money name names negotiated new number old ones only other owe owes part payable penalty phone phones place
possible predict previous printed probably problem problems purchase purchased purchases quantity question raise raised range reason receive received
recently reduce refund reject related remaining require required respect respond return returned review right rises risk rules same save second
seen separate sheet show shown sign signed similar single smallest start started stay summary suspicious together total trend type unusual usually
valid value wait warranty whether whole word work worth wrong
when where which who why will with would year you your""".split())
# What people call things, by a word in the official item name.
EVERYDAY_NAMES = {"respirator": "mask, face mask", "helmet": "hard hat", "monitor": "screen, display", "toner": "ink, cartridge",
                  "bin bags": "trash bags, garbage bags", "carton": "box", "shelf": "rack", "desk": "table", "stretch film": "cling wrap",
                  "vest": "hi-vis, safety jacket", "tissue": "tissues", "cabinet": "drawers"}
REFERS_BACK = re.compile(r"\b(it|its|that|this|they|their|them|those|these|same|there|one|ones|instead|too|also|again|previous|above)\b", re.IGNORECASE)
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
SLANG_NUMBERS = re.compile(r"(?<![\w.%])[24](?![\w.%])")  # "paying 2 much 4 tape"


FILE_WORDS = re.compile(r"\b(pdf|excel|xlsx|workbook|spreadsheet|file|download|export)\b", re.IGNORECASE)
ASKS_BACK = re.compile(r"\b(do|would|did) you\b|\byou (want|need|like|mean)\b|\bwhat (information|details?) (do|would|are)\b", re.IGNORECASE)


def _with_everyday_names(description: str) -> str:
    also = next((names for word, names in EVERYDAY_NAMES.items() if word in description.lower()), "")
    return f"{description} [also called {also}]" if also else description


def with_latest_period(rewritten: str, message: str, latest_question: str, catalogue: Catalogue) -> str:
    """'same for Blue Dune' means the period of the latest question, not of an older one."""
    used, latest = catalogue.period_in(rewritten), catalogue.period_in(latest_question)
    if not used or not latest or used == latest or catalogue.period_in(message):
        return rewritten
    return re.sub(re.escape(used), latest.capitalize(), rewritten, flags=re.IGNORECASE)


def rules(catalogue: Catalogue) -> str:
    return f"""You read a message typed to a procurement assistant and say what the person means. The message can be slang, misspelled, a few words, a follow-up, or in any language.
Reply with ONE line, nothing else:
HELLO if it is only a greeting or small talk.
THANKS if it only says thanks or goodbye.
HELP if it asks what you can do or how to use you. Not if it asks how to improve, save money or what to do about the business.
OK only if it is already one clear, complete question or request in correct, formal English.
Otherwise the message rewritten as one clear, complete English question or request. Never answer it. Never ask the person something.
When rewriting:
- Keep every name, number, date and condition. Never add a supplier, number or date that was not mentioned.
- If it is a follow-up, take the missing supplier, item or period from the latest question. If it is complete by itself, ignore the conversation.
- Be brief. Do not add details or explanations.
- Correct misspelled names using these lists. Keep names that are not in the lists as they are.
Suppliers: {'; '.join(names[0] for names in catalogue.vendors.values())}
Items: {'; '.join(_with_everyday_names(item.description) for item in catalogue.items)}
Examples:
gloves price -> What price do we pay for the nitrile gloves, and what is the contract price?
r we paying 2 much 4 tape -> Are we overpaying for the clear packing tape compared with online market prices?
top vendor -> Which supplier did we spend the most with?
safe harbr spend feb -> How much did we spend with Safe Harbour PPE Trading LLC in February?
how much cash will we need soon -> What is our forecast total spend for the next 30 days?
tell me about palmlin -> How much did we spend with Palmline, and do its invoices break the contract?
tape supposed to cost? -> What is the contract price of the clear packing tape?
getting ripped off on tape? -> Are we overpaying for the clear packing tape compared with online market prices?
has palmlin stuck to the deal since june -> Which Palmline invoices since June break their contract?
is 30 ok for floor cleaner -> Is AED 30 a normal price for the floor cleaner compared with its contract price?
who sells tape / cheapest supplier for tape -> Which supplier sells us the clear packing tape, and at what average price?
did tape get more expensive -> How did the average price of the clear packing tape change over time?
when must i pay palmlin -> Within how many days must we pay Palmline's invoices under the contract?
can palmline raise its prices -> How much may Palmline raise its prices under the contract?
weird prices? -> Were there any unusual unit prices?
vendors? -> List all our suppliers by how much we spend with each.
5 biggest bills -> List our 5 biggest invoices.
check q1 -> Which Q1 invoices break their contracts?
if tape costs 8% more -> What happens to our total spend next month if the price of clear packing tape rises by 8%?
more about the palmline one (after an audit that lists INV-PLP-0002) -> Show me everything about INV-PLP-0002.
zeta invoices -> Which invoices did we get from Zeta?
nokia phones cost? -> How much did we pay for Nokia phones?
put that in a pdf (after an audit of Q2) -> Create a PDF report of the Q2 audit.
how should i improve things -> What should we do to improve our procurement and save money?
can i get a report about tape prices -> Create a report about the clear packing tape prices.
make report of all problems and what if they continue -> Create a PDF report of all problems, and what will they cost if they continue?"""


def is_tidy(text: str, catalogue: Catalogue, follows: bool) -> bool:
    """A complete, correctly written English question needs no rewording."""
    words = re.findall(r"[A-Za-z][\w-]*", text)
    if not text.isascii() or len(words) < 5 or not re.match(r"[A-Z]", text) or text[-1] not in ".?!":
        return False
    if follows and REFERS_BACK.search(text):
        return False
    # Codes and periods such as Q2 or 140x70cm are not misspelled words.
    return all(w.lower() in PLAIN_WORDS or catalogue.is_known_word(w) for w in re.findall(r"(?<![\w-])[A-Za-z]+(?:'[a-z]+)?(?![\w-])", text.replace("'s", "")))


def full_invoice_numbers(text: str, catalogue: Catalogue) -> str:
    """'inv acm 16' and 'invoice 16 from Acme' both become INV-ACM-0016."""
    codes = "|".join(catalogue.invoice_codes)

    def spelled_out(match: re.Match) -> str:
        is_year = match["number"].startswith("20") and len(match["number"]) == 4 and not match["inv"]
        return match[0] if is_year else f"INV-{match['code'].upper()}-{int(match['number']):04d}"

    text = re.sub(rf"(?<![\w-])(?P<inv>inv(?:oice)?[\s_#-]*)?(?P<code>{codes})[\s_#-]*(?P<number>\d{{1,4}})\b", spelled_out, text, flags=re.IGNORECASE)
    named = [code for code, vendor in catalogue.invoice_codes.items() if catalogue.names_vendor(text, vendor)]
    if len(named) == 1:
        text = re.sub(r"\b(?:invoice|inv)\s*(?:no\.?|number|num|nr)?\s*#?\s*(\d{1,4})\b(?!\s*(?:%|days?|units?|-|/))",
                      lambda m: f"INV-{named[0]}-{int(m[1]):04d}", text, flags=re.IGNORECASE)
    return text


ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4, "5th": 4,
            "sixth": 5, "6th": 5, "last": -1}


def answer_to_choice(message: str, latest_question: str, latest_answer: str, catalogue: Catalogue) -> str | None:
    """After 'Which invoice do you mean: A, B or C?', 'the acme one' or 'the second' picks one. Done by code, not the model."""
    asked = re.match(r"Which \w+ do you mean: (.+)\?$", latest_answer.strip())
    if not asked:
        return None
    options = re.split(r", | or ", asked[1])
    words = set(re.findall(r"[a-z0-9]+", message.lower()))
    chosen = [option for option in options if (code := re.match(r"INV-([A-Z]+)-", option))
              and catalogue.names_vendor(message, catalogue.invoice_codes.get(code[1], ""))]
    chosen = chosen or [option for option in options if option.lower() in message.lower()]
    chosen = chosen or [option for option in options if words & set(re.findall(r"[a-z0-9]+", option.lower())) - {"of", "the", "and"}]
    if len(chosen) != 1:
        ordinal = next((ORDINALS[w] for w in words if w in ORDINALS), None)
        if ordinal is None or ordinal >= len(options):
            return None
        chosen = [options[ordinal]]
    replaced = re.sub(r"\b(?:invoice|inv)\s*(?:no\.?|number|#)?\s*\d{1,4}\b", chosen[0], latest_question, count=1, flags=re.IGNORECASE)
    return replaced if replaced != latest_question else f"{latest_question.rstrip('?')}, meaning {chosen[0]}?"


# 'zentrx spend julyy' once became 'Which invoices did we get from Zentrix in July?': the money question was lost.
MONEY_ASKED = re.compile(r"\b(spend|spent|spending|cost|costs|paid|pay|paying)\b", re.IGNORECASE)
MONEY_KEPT = re.compile(r"\b(spend|spent|spending|cost|costs|costing|paid|pay|paying|payment|price|prices|total|amount|AED|budget|forecast|save|saving|savings|overpay\w*|money|cheap\w*|expensive)\b", re.IGNORECASE)


def problem_with(rewritten: str, original: str, earlier: str, catalogue: Catalogue) -> str:
    """Why this rewording may not be used, or '' if it is safe."""
    said = numbers_in(original)
    known = said | numbers_in(earlier) | {"30"} | {str(y) for y in range(catalogue.first_day.year, catalogue.last_day.year + 1)}
    known |= numbers_in(" ".join(f"{i.sku} {i.description}" for i in catalogue.items))
    if added := numbers_in(rewritten) - known:
        return f"added the number {', '.join(sorted(added))}"
    if lost := numbers_in(SLANG_NUMBERS.sub(" ", original)) - numbers_in(rewritten):
        return f"lost the number {', '.join(sorted(lost))}"
    if FILE_WORDS.search(rewritten) and original.isascii() and not re.search(r"pdf|exc?el|xlsx|sheet|file|download|export|report|print|save", original, re.IGNORECASE):
        return "added a request for a file"
    if re.search(r"\b(report|pdf|excel|xlsx|spreadsheet|workbook)\b", original, re.IGNORECASE) and not re.search(
            r"\b(report|pdf|excel|xlsx|spreadsheet|workbook|file)\b", rewritten, re.IGNORECASE):
        return "lost the request for a file"
    if MONEY_ASKED.search(original) and not MONEY_KEPT.search(rewritten):
        return "lost that the message asks about money"
    if ASKS_BACK.search(rewritten) and not ASKS_BACK.search(original):
        return "asks the person instead of rewording"
    if original.isascii():  # names in another alphabet cannot be compared
        for names in catalogue.vendors.values():
            if catalogue.names_vendor(rewritten, names[0]) and not catalogue.names_vendor(f"{original} {earlier}", names[0]):
                return f"added the supplier {names[0]}"
    words = re.findall(r"[a-z0-9]+", rewritten.lower())
    for name in catalogue.unknown_names(original):
        if not get_close_matches(name.lower(), words, n=1, cutoff=0.7):
            return f"lost the name {name}"
    return ""
