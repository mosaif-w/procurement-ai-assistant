"""The question screen. Start it with: .venv\\Scripts\\python.exe -m streamlit run app.py"""

import re
from datetime import datetime
from pathlib import Path

import streamlit as st

from procurement_ai.agent.assistant import Answer, Assistant, Step
from procurement_ai.agent.memory import Memory
from procurement_ai.config import DB_PATH
from procurement_ai.ingestion.pipeline import ingest
from procurement_ai.reporting.overview import Overview, overview

EXAMPLES = [  # (icon, title, the full question)
    ("fact_check", "Audit the Q3 invoices",
     "Audit all Q3 invoices against their signed vendor contracts, list every billing discrepancy with exact page "
     "citations, and export the findings to Excel."),
    ("storefront", "Compare a price with the market",
     "Compare our average unit price paid for the HP 26A toner over the last 90 days against current live online market "
     "prices, and tell me if we are overpaying."),
    ("trending_up", "Forecast the next 30 days",
     "Forecast our total procurement spend for the next 30 days with confidence bounds, highlight the primary cost "
     "driver, and generate a PDF executive report."),
    ("leaderboard", "Rank our suppliers", "Which supplier did we spend the most with?"),
    ("gavel", "Ask about a contract", "What happens if Palmline delivers late?"),
    ("tune", "Try a what-if", "If we order 20% less furniture next month, how does our total spend change?"),
]
PERIODS = ["All invoices", "Q1", "Q2", "Q3", "Q4"]
MIME = {".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".pdf": "application/pdf"}
AVATARS = {"user": ":material/person:", "assistant": ":material/receipt_long:"}
STYLE = """<style>
.stMainBlockContainer, [data-testid="stBottomBlockContainer"] {max-width: 1040px;}
.stMainBlockContainer {padding-top: 4.2rem;}
.app-header {display: flex; align-items: center; gap: 14px; padding-bottom: 14px; margin-bottom: 6px; border-bottom: 1px solid #E1E6EA;}
.app-mark {width: 42px; height: 42px; border-radius: 10px; background: #0F4C5C; color: #fff; display: grid; place-items: center;
           font-weight: 700; font-size: 17px; letter-spacing: .5px;}
.app-name {font-size: 1.4rem; font-weight: 650; line-height: 1.25; color: #16242E;}
.app-sub {font-size: .88rem; color: #5A6B78;}
.app-local {margin-left: auto; font-size: .8rem; color: #14633F; background: #E7F4EC; border-radius: 999px; padding: 4px 12px; white-space: nowrap;}
[data-testid="stMetric"] {background: #fff;}
[data-testid="stMetricValue"] {font-size: 1.55rem; font-variant-numeric: tabular-nums;}
[class*="st-key-example"] button {min-height: 3.1rem;}
[class*="st-key-example"] button, [class*="st-key-example"] button > div {justify-content: flex-start; text-align: left; width: 100%;}
[data-testid="stChatMessage"] code {font-size: .74rem; color: #43545F; background: #EEF2F4; border-radius: 5px; padding: 1px 6px; white-space: nowrap;}
[data-testid="stChatMessage"] li {margin-bottom: .45rem;}
</style>"""


@st.cache_resource(show_spinner="Starting the local AI model. This takes up to a minute...")
def get_assistant() -> Assistant:
    if not DB_PATH.exists():
        ingest()
    assistant = Assistant(memory=Memory())
    assistant.warm_up()
    return assistant


@st.cache_resource(show_spinner=False)
def get_overview(_assistant: Assistant) -> Overview:
    return overview(_assistant.tools)


def to_markdown(text: str) -> str:
    """Web sources become links; document sources are shown as small labels so the page number stands out."""
    text = text.replace("$", "\\$")
    text = re.sub(r"\[(https?://[^\]]+)\]",
                  lambda m: f"[{re.sub(r'^https?://(www[.])?|/.*$', '', m[1])}]({m[1]})", text)
    return re.sub(r"\[([^\]]+ \| (?:Page|Row)[^\]]*|and \d+ more[^\]]*|Forecast from[^\]]*|Invoice database)\]", r"`\1`", text)


def download(path: Path, key: str) -> None:
    if path.exists():
        kind = "Excel workbook" if path.suffix == ".xlsx" else "PDF report"
        st.download_button(f"Download {kind}", path.read_bytes(), path.name, MIME[path.suffix], key=key, type="primary",
                           icon=":material/download:", help=path.name)


def to_saved(asked: str, answer: Answer) -> dict:
    """One question and answer as plain data, so the conversation can be opened again later."""
    return {"asked": asked, "text": answer.text, "answered": answer.answered, "understood": answer.understood,
            "learned": answer.learned, "seconds": answer.seconds, "stopped_by": answer.stopped_by,
            "steps": [{"tool": s.tool, "arguments": s.arguments, "outcome": s.outcome, "seconds": s.seconds,
                       "files": [str(f) for f in s.files]} for s in answer.steps]}


def from_saved(turn: dict) -> tuple[str, Answer]:
    steps = [Step(s["tool"], s["arguments"], s["outcome"], s["seconds"], tuple(Path(f) for f in s["files"]))
             for s in turn["steps"]]
    return turn["asked"], Answer(turn["text"], turn["answered"], [], steps, turn["stopped_by"], turn["seconds"],
                                 turn["understood"], turn["learned"])


def rated(memory: Memory, asked: str, answer: Answer, key: str) -> None:
    """Thumbs up: understand this message the same way next time. Thumbs down: forget that, and ask what was meant."""
    if st.session_state.get(key) == 1:
        if memory.learn(asked, answer.understood or asked, "liked"):
            st.toast("Thanks. I will read this question the same way next time.", icon=":material/school:")
        else:
            st.toast("Thanks. This message depends on the conversation, so I don't learn it on its own.",
                     icon=":material/thumb_up:")
    elif st.session_state.get(key) == 0:
        memory.unlearn(asked)
        st.session_state.correcting = asked


def show(answer: Answer, key: str) -> None:
    if answer.understood:
        learned = " (as you taught me)" if answer.learned else ""
        st.caption(f":material/lightbulb: I understood{learned}: {to_markdown(answer.understood)}")
    if answer.answered:
        st.markdown(to_markdown(answer.text))
    else:
        st.info(answer.text, icon=":material/help:" if answer.text.startswith("Which ") else ":material/search_off:")
    for number, path in enumerate(answer.files):
        download(path, f"{key}-{number}")
    if not answer.steps:
        return
    with st.expander(f"How I got this ({answer.seconds:.0f} seconds)", icon=":material/account_tree:"):
        for step in answer.steps:
            used = ", ".join(f"{k}: {v}" for k, v in step.arguments.items() if v not in ("", None))
            st.markdown(f"**{step.tool.replace('_', ' ').capitalize()}** ({step.seconds:.1f} s)")
            st.code(f"{used or 'no settings'}\n-> {step.outcome}", language=None, wrap_lines=True)


def header() -> None:
    st.markdown(STYLE + """<div class="app-header"><div class="app-mark">PA</div>
<div><div class="app-name">Procurement assistant</div><div class="app-sub">Invoices, contracts, prices and forecasts</div></div>
<div class="app-local">Runs on this computer</div></div>""", unsafe_allow_html=True)


def key_figures(figures: Overview) -> None:
    columns = st.columns(4)
    columns[0].metric("Invoices", f"{figures.invoices:,}", border=True)
    columns[1].metric("Spend before VAT", f"AED {figures.spend_aed / 1e6:,.2f}M", border=True, help=f"AED {figures.spend_aed:,.2f}")
    columns[2].metric("Billing problems", figures.problems, border=True, help=figures.money_at_risk_text)
    columns[3].metric("Next 30 days", f"AED {figures.forecast_aed / 1e3:,.0f}K", border=True,
                      help=f"Forecast, {figures.forecast_change_pct:+.1f}% compared with the last 30 days")


def start_screen(assistant: Assistant) -> None:
    key_figures(get_overview(assistant))
    st.markdown("##### What would you like to know?")
    for row in range(0, len(EXAMPLES), 3):
        for column, (icon, title, full) in zip(st.columns(3), EXAMPLES[row:row + 3]):
            if column.button(title, icon=f":material/{icon}:", key=f"example-{title}", help=full, use_container_width=True):
                st.session_state.pending = full
                st.rerun()


def new_conversation() -> None:
    st.session_state.history = []
    st.session_state.conversation = f"{datetime.now():%Y%m%d%H%M%S%f}"
    st.session_state.pop("correcting", None)


def past_conversations(memory: Memory) -> None:
    st.subheader("Past conversations")
    if not memory.conversations:
        st.caption("Your conversations are saved here, on this computer.")
    for saved in memory.conversations[:8]:
        if st.button(saved["title"], key=f"open-{saved['id']}", icon=":material/chat:", help=saved["when"],
                     use_container_width=True):
            st.session_state.history = [from_saved(turn) for turn in saved["turns"]]
            st.session_state.conversation = saved["id"]
            st.session_state.pop("correcting", None)
            st.rerun()
    with st.expander("What I have learned", icon=":material/school:"):
        st.markdown(memory.summary().replace("\n- ", "\n\n- ").replace("\n", "  \n"))
        st.caption('Teach me a word in the chat: "when I say stationery I mean office supplies". '
                   'Say "forget what stationery means" to undo it.')


def sidebar(assistant: Assistant) -> None:
    catalogue = assistant.tools.catalogue
    with st.sidebar:
        if st.button("New conversation", icon=":material/add:", use_container_width=True):
            new_conversation()
            st.rerun()
        if assistant.memory:
            past_conversations(assistant.memory)
        st.subheader("Reports")
        period = st.selectbox("Invoices to include", PERIODS)
        for label, kind, icon in (("Create Excel audit", "excel", "table_view"), ("Create PDF report", "pdf", "picture_as_pdf")):
            if st.button(label, icon=f":material/{icon}:", use_container_width=True):
                with st.spinner("Creating the report..."):
                    st.session_state.report = assistant.tools.create_report(
                        kind, "all" if period == PERIODS[0] else period).files[0]
        if "report" in st.session_state:
            download(st.session_state.report, "sidebar-report")
        st.subheader("Documents")
        st.caption(f"{len(catalogue.vendors)} suppliers, {len(catalogue.items)} items. Invoices from "
                   f"{catalogue.first_day:%d %b %Y} to {catalogue.last_day:%d %b %Y}.")
        if st.button("Check for new files", icon=":material/sync:", use_container_width=True):
            with st.spinner("Reading documents..."):
                summary = ingest()
            st.session_state.notice = (f"{summary.added} added, {summary.unchanged} unchanged, "
                                       f"{summary.removed_documents} removed, {len(summary.failed)} could not be read.")
            for path, reason in summary.failed.items():
                st.session_state.notice += f"\n\n{path}: {reason}"
            get_assistant.clear()  # the search index, lists and figures may have changed
            get_overview.clear()
            st.rerun()
        if notice := st.session_state.pop("notice", None):
            st.success(notice)
        st.subheader("Privacy")
        st.caption("Your documents stay on this computer. Only product names and general questions are sent to web search.")


def main() -> None:
    st.set_page_config(page_title="Procurement assistant", page_icon=":material/receipt_long:", layout="wide",
                       initial_sidebar_state="expanded")
    header()
    assistant = get_assistant()
    sidebar(assistant)
    history = st.session_state.setdefault("history", [])
    conversation = st.session_state.setdefault("conversation", f"{datetime.now():%Y%m%d%H%M%S%f}")
    memory = assistant.memory
    if toast := st.session_state.pop("toast", None):  # set just before the page reloaded
        st.toast(toast, icon=":material/school:")

    question = st.chat_input("Ask in your own words, short or long") or st.session_state.pop("pending", None)
    start = st.empty()  # emptied at once when a question is asked
    if not history and not question:
        with start.container():
            start_screen(assistant)

    for number, (asked, answer) in enumerate(history):
        st.chat_message("user", avatar=AVATARS["user"]).write(asked)
        with st.chat_message("assistant", avatar=AVATARS["assistant"]):
            show(answer, f"answer-{number}")
            if memory and answer.steps:
                key = f"rating-{conversation}-{number}"
                st.feedback("thumbs", key=key, on_change=rated, args=(memory, asked, answer, key))
    correcting = st.session_state.get("correcting")
    if memory and correcting and not question:
        with st.form("correction", clear_on_submit=True, border=True):
            st.markdown(f"**What did you mean by** \"{correcting}\"? I will answer that now, and remember it.")
            meant = st.text_input("What you meant", placeholder="For example: How much did we spend on toner in Q3?",
                                  label_visibility="collapsed")
            if st.form_submit_button("Teach me", icon=":material/school:", type="primary") and meant.strip():
                st.session_state.teach_from = st.session_state.pop("correcting")
                st.session_state.pending = meant.strip()
                st.rerun()
    if question:
        st.chat_message("user", avatar=AVATARS["user"]).write(question)
        with st.chat_message("assistant", avatar=AVATARS["assistant"]), st.status("Reading your question...") as status:
            earlier = [(a.understood or q, a.text) for q, a in history if a.steps or a.text.startswith("Which ")]  # for follow-ups such as "and in Q3?"
            answer = assistant.ask(question, progress=lambda text: status.update(label=f"{text}..."), history=earlier)
        history.append((question, answer))
        if memory:
            if (taught := st.session_state.pop("teach_from", None)) and answer.answered and answer.steps:
                if memory.learn(taught, answer.understood or question, "corrected"):
                    st.session_state.toast = f'Learned: next time "{taught}" means "{answer.understood or question}".'
            memory.save_conversation(conversation, [to_saved(q, a) for q, a in history])
        st.rerun()


main()
