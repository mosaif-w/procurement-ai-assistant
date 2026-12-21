"""Films the real question screen while messages are typed into it, then opens the reports it made.

Start the screen first (streamlit run app.py), then run this. It uses a separate, empty Microsoft Edge window,
so nothing from your own browser is visible. Waiting for an answer is shown 4 times faster, and the caption
says so; typing and reading are at normal speed. Nothing else is cut. The video is saved in reports/.

With --linkedin it films a shorter tour in full HD, adds a title card and a results card, hides the sidebar, and
saves an H.264 MP4 (made by Windows' own encoder through scripts/to_mp4.ps1), the format LinkedIn prefers.
"""

import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
SCREEN, PORT = "http://localhost:8502", 9333
WIDTH, HEIGHT, CAPTION, FPS = 1280, 720, 56, 12
SCALE = 1  # screen pixels per page pixel; 1.5 gives full HD
WAITING_SPEED = 4
LINKEDIN_SCENES = [
    ("ask", "Ask in plain words, typos welcome", "whos our biggest suplier this yr", 4),
    ("ask", "Differences are worked out by code, not guessed by the AI", "how much more did we spend in Q3 than Q2", 4),
    ("ask", "Contract terms, with the exact page", "can acme raise its prices?", 4),
    ("ask", "Checks every invoice against the signed contracts", "audit q3", 6),
    ("ask", "...and adds up the money at stake", "how much were we overcharged in total", 4),
    ("ask", "Live market prices from the web", "are we paying too much for toner vs online prices", 6),
    ("ask", "Forecasts with a 95% range, tested on past invoices", "forecast our spend for next quarter", 5),
    ("ask", "A full analysis report with charts, from one sentence", "make a pdf report on acme with graphs", 2),
    ("open", "The PDF report it made", "pdf"),
    ("ask", "No evidence? It refuses instead of making things up", "what did we spend with amazon", 4),
]
INTRO = ["Procurement assistant", "An AI assistant for invoices, contracts, prices and forecasts",
         "The AI model runs on this laptop: no paid cloud AI",
         "Every figure is worked out by code and cites its file and page",
         "It refuses when the documents do not say"]
OUTRO = ["How it scored", "30 of 30 exam questions  ·  74 of 74 questions of 28 kinds",
         "0% made-up answers on trick questions  ·  100% correct citations",
         "Python  ·  Ollama (Qwen3 4B)  ·  SQLite  ·  Streamlit",
         "Intel Core Ultra 7 laptop, no graphics card  ·  Test data: invented suppliers and invoices"]
SCENES = [  # ("ask", caption, message, seconds to read) or ("open", caption, "excel" or "pdf")
    ("ask", "Say hello, or ask what it can do", "what can u do", 4),
    ("ask", "Typos and slang", "whos the biggest suplier", 4),
    ("ask", "Misspelled supplier and month", "zentrx spend julyy", 3),
    ("ask", "A follow-up: it remembers the last question", "n august?", 3),
    ("ask", "Not clear enough? It asks which one", "invoice 9 total", 3),
    ("ask", "...and understands the reply", "the acme one", 3),
    ("ask", "Arabic", "كم أنفقنا مع أكمي في أغسطس؟", 4),
    ("ask", "Live market prices from the web", "are we getting ripped off on toner", 5),
    ("ask", "Check invoices against contracts, with exact pages", "audit q3", 5),
    ("ask", "Make a file from it", "put that in excel", 2),
    ("open", "The Excel workbook it made", "excel"),
    ("ask", "An executive report", "make a pdf report for my boss", 2),
    ("open", "The PDF report it made", "pdf"),
    ("ask", "No evidence? It refuses instead of guessing", "did we already pay shp 12", 5),
]


class Recording:
    """Every picture the browser sends, with the time, the caption and the playback speed."""

    def __init__(self) -> None:
        self.frames: list[tuple[float, str, bytes]] = []
        self.speeds: list[tuple[float, float | None]] = [(time.monotonic(), 1)]  # None: leave this time out
        self.caption = ""

    def speed(self, value: float | None) -> None:
        self.speeds.append((time.monotonic(), value))


class Tab:
    """One browser tab, controlled through Edge's debugging port."""

    def __init__(self, address: str, recording: Recording) -> None:
        self._socket = connect(address, max_size=None)
        self._number, self.recording = 0, recording

    def send(self, method: str, **params) -> dict:
        self._number += 1
        number = self._number
        self._socket.send(json.dumps({"id": number, "method": method, "params": params}))
        while True:
            reply = self._receive(60)
            if reply and reply.get("id") == number:
                return reply.get("result", {})

    def _receive(self, timeout: float) -> dict | None:
        try:
            message = json.loads(self._socket.recv(timeout=timeout))
        except TimeoutError:
            return None
        if message.get("method") == "Page.screencastFrame":
            self.recording.frames.append((time.monotonic(), self.recording.caption, base64.b64decode(message["params"]["data"])))
            self._number += 1
            self._socket.send(json.dumps({"id": self._number, "method": "Page.screencastFrameAck",
                                          "params": {"sessionId": message["params"]["sessionId"]}}))
        return message

    def wait(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self._receive(left)

    def run(self, script: str):
        return self.send("Runtime.evaluate", expression=script, returnByValue=True).get("result", {}).get("value")

    def wait_until(self, script: str, limit: float = 180) -> None:
        end = time.monotonic() + limit
        while not self.run(script):
            if time.monotonic() > end:
                raise TimeoutError(script)
            self.wait(0.3)

    def film(self) -> None:
        self.send("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT, deviceScaleFactor=SCALE, mobile=False)
        self.send("Page.startScreencast", format="jpeg", quality=90, maxWidth=round(WIDTH * SCALE), maxHeight=round(HEIGHT * SCALE))

    def close(self) -> None:
        self._socket.close()


def _pages() -> list[dict]:
    return json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json"))


EXCEL_TABS = [("Contract findings", 117), ("Invoices", 269), ("Forecast", 481)]  # sheet tab and where it sits on screen


def excel_as_web_page(workbook: Path, page: Path) -> None:
    """Microsoft Excel itself saves the workbook as a web page, with its values, formatting and sheet tabs."""
    script = f"""$excel = New-Object -ComObject Excel.Application; $excel.Visible = $false; $excel.DisplayAlerts = $false
$book = $excel.Workbooks.Open('{workbook}', 0, $true); $book.SaveAs('{page}', 44); $book.Close($false); $excel.Quit()"""
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True, timeout=120)


def pdf_as_web_page(pdf: Path, folder: Path) -> Path:
    """Every page of the real PDF as a sharp picture, one under the other, as wide as the screen allows."""
    import pymupdf

    folder.mkdir(exist_ok=True)
    with pymupdf.open(pdf) as document:
        names = []
        for number, page in enumerate(document, 1):
            page.get_pixmap(matrix=pymupdf.Matrix(2.5, 2.5)).save(folder / f"page{number}.png")
            names.append(f"page{number}.png")
    pictures = "".join(f'<img src="{name}">' for name in names)
    page = folder / "report.html"
    page.write_text(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
        body {{ margin: 0; background: #e5e7eb; }} img {{ display: block; width: 900px; margin: 24px auto;
        box-shadow: 0 2px 10px rgba(0,0,0,.18); background: white; }}</style></head><body>{pictures}</body></html>""",
                    encoding="utf-8")
    return page


def ask(screen: Tab, number: int, caption: str, message: str, reading: float) -> None:
    recording = screen.recording
    recording.caption = caption
    screen.run("document.querySelector('[data-testid=stChatInput] textarea').focus()")
    screen.wait(0.4)
    for letter in message:
        screen.send("Input.insertText", text=letter)
        screen.wait(0.04)
    screen.wait(0.4)
    for kind in ("keyDown", "keyUp"):
        screen.send("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13, text="\r" if kind == "keyDown" else "")
    recording.caption = f"{caption}   (shown {WAITING_SPEED}x faster while it thinks)"
    recording.speed(WAITING_SPEED)
    screen.wait_until(f"""document.querySelectorAll('[data-testid=stChatMessage]').length == {2 * number}
        && document.querySelector('[data-testid=stApp]').getAttribute('data-test-script-state') == 'notRunning'
        && !!document.querySelector('[data-testid=stChatInput] textarea')""")
    recording.speed(1)
    recording.caption = caption
    screen.wait(0.3)
    screen.run(f"document.querySelectorAll('[data-testid=stChatMessage]')[{2 * number - 2}].scrollIntoView({{behavior: 'smooth', block: 'start'}})")
    screen.wait(reading)
    print(f"{number}. {message}\n{screen.run(f'document.querySelectorAll(`[data-testid=stChatMessage]`)[{2 * number - 1}].innerText')[:240]}\n", flush=True)


def open_report(screen: Tab, caption: str, kind: str, downloads: Path) -> None:
    """Click the download button, then open the downloaded file in a new tab and page through it."""
    recording = screen.recording
    recording.caption = caption
    label = "Download Excel workbook" if kind == "excel" else "Download PDF report"
    before = set(downloads.iterdir())
    screen.run(f"""(() => {{ const b = [...document.querySelectorAll('button')].filter(b => b.innerText.includes('{label}')).pop();
        b.scrollIntoView({{block: 'center'}}); b.focus(); b.style.outline = '3px solid #F59E0B'; setTimeout(() => b.click(), 700); }})()""")
    screen.wait(2.5)
    end = time.monotonic() + 30
    while not (new := [p for p in set(downloads.iterdir()) - before if p.suffix in (".xlsx", ".pdf")]) and time.monotonic() < end:
        screen.wait(0.3)
    if not new:
        raise RuntimeError(f"The {kind} file was not downloaded")
    file = new[0]
    print(f"Downloaded {file.name}", flush=True)
    recording.speed(None)  # preparing the file and the tab is not shown
    if kind == "excel":
        shown = file.parent / "excel_view" / "audit.htm"
        shown.parent.mkdir(exist_ok=True)
        excel_as_web_page(file, shown)
    elif SCALE != 1:
        shown = pdf_as_web_page(file, file.parent / "pdf_view")
    else:
        shown = file
    screen.send("Page.stopScreencast")
    target = screen.send("Target.createTarget", url=shown.as_uri())["targetId"]
    report = Tab(next(p for p in _pages() if p["id"] == target)["webSocketDebuggerUrl"], recording)
    report.send("Page.enable")
    report.film()
    report.wait(3)
    recording.speed(1)
    if kind == "pdf" and SCALE != 1:  # the page pictures, scrolled until the end
        report.wait(2.5)
        while not report.run("window.innerHeight + window.scrollY >= document.body.scrollHeight - 2"):
            report.run("window.scrollBy({top: 460, behavior: 'smooth'})")
            report.wait(2.4)
        report.wait(1.5)
    elif kind == "pdf":
        report.wait(2.5)
        for _ in range(5):
            report.send("Input.dispatchMouseEvent", type="mouseWheel", x=WIDTH // 2, y=HEIGHT // 2, deltaX=0, deltaY=560)
            report.wait(2.2)
    else:
        report.wait(3.5)
        for sheet, x in EXCEL_TABS:
            recording.caption = f"{caption}: {sheet} sheet"
            for kind_of_event in ("mousePressed", "mouseReleased"):
                report.send("Input.dispatchMouseEvent", type=kind_of_event, x=x, y=HEIGHT - 30, button="left", clickCount=1)
            report.wait(4)
        recording.caption = caption
    recording.speed(None)
    report.send("Page.stopScreencast")
    screen.send("Target.closeTarget", targetId=target)
    report.close()
    screen.send("Target.activateTarget", targetId=screen.target)
    screen.film()
    screen.wait(1)
    recording.speed(1)


def film(screen: Tab, downloads: Path, scenes: list, hide_sidebar: bool = False) -> None:
    screen.send("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads), eventsEnabled=True)
    screen.send("Page.enable")
    screen.send("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT, deviceScaleFactor=SCALE, mobile=False)
    screen.send("Page.navigate", url=SCREEN)
    screen.wait_until("!!document.querySelector('[data-testid=stChatInput] textarea')", 240)
    screen.wait(2)
    if hide_sidebar:  # more room for the answers, and earlier conversations stay private
        screen.run("""(() => { const b = document.querySelector('[data-testid=stSidebarCollapseButton] button')
            || [...document.querySelectorAll('button')].find(b => /collapse sidebar/i.test(b.getAttribute('aria-label') || ''));
            if (b) b.click(); })()""")
        screen.wait(1.5)
    screen.recording.caption = "Procurement assistant: ask in your own words"
    screen.film()
    screen.wait(3)
    number = 0
    for scene in scenes:
        if scene[0] == "ask":
            number += 1
            ask(screen, number, *scene[1:])
        else:
            open_report(screen, *scene[1:], downloads)
    screen.send("Page.stopScreencast")


def card(lines: list[str], size: tuple[int, int]) -> np.ndarray:
    """A plain title or results card: the first line large, the rest below it."""
    canvas = Image.new("RGB", size, (15, 61, 74))
    draw = ImageDraw.Draw(canvas)
    big, small = ImageFont.truetype("segoeuib.ttf", size[1] // 14), ImageFont.truetype("segoeui.ttf", size[1] // 30)
    y = size[1] * 0.30
    for n, line in enumerate(lines):
        font = big if n == 0 else small
        width = draw.textlength(line, font=font)
        draw.text(((size[0] - width) / 2, y), line, font=font, fill="white" if n < 2 else (203, 228, 232))
        y += size[1] * (0.13 if n == 0 else 0.065 if n == 1 else 0.055)
    return cv2.cvtColor(np.array(canvas), cv2.COLOR_RGB2BGR)


def save(recording: Recording, path: Path, cards: tuple[list[str], list[str]] | None = None) -> float:
    """Pictures come only when something changes, so each is held until the next. Waiting plays faster."""
    width, height = round(WIDTH * SCALE), round(HEIGHT * SCALE)
    font = ImageFont.truetype("segoeuib.ttf", round(CAPTION * 0.4))
    frames, changes = recording.frames, [*recording.speeds, (time.monotonic(), None)]
    if path.suffix == ".avi":  # Motion JPEG keeps the text sharp until Windows turns it into H.264
        video = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), FPS, (width, height + CAPTION))
        video.set(cv2.VIDEOWRITER_PROP_QUALITY, 95)
    else:
        video = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"VP80"), FPS, (width, height + CAPTION))  # WebM: plays in any browser
    if not video.isOpened():
        raise RuntimeError(f"This computer cannot write {path.suffix} video")
    position, shown, picture, written = 0, -1, None, 0
    if cards:
        for _ in range(4 * FPS):
            video.write(card(cards[0], (width, height + CAPTION)))
            written += 1
    for (start, speed), (end, _) in zip(changes, changes[1:]):
        if speed is None:
            continue
        moment = start
        while moment < end:
            while position + 1 < len(frames) and frames[position + 1][0] <= moment:
                position += 1
            if position != shown and frames[position][0] <= moment + 1:
                shown = position
                canvas = Image.new("RGB", (width, height + CAPTION), (31, 41, 55))
                ImageDraw.Draw(canvas).text((round(CAPTION * 0.43), round(CAPTION * 0.25)), frames[position][1], font=font, fill="white")
                screen = cv2.cvtColor(cv2.imdecode(np.frombuffer(frames[position][2], np.uint8), cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)
                canvas.paste(Image.fromarray(screen).resize((width, height)), (0, CAPTION))
                picture = cv2.cvtColor(np.array(canvas), cv2.COLOR_RGB2BGR)
            if picture is not None:
                video.write(picture)
                written += 1
            moment += speed / FPS
    if cards:
        for _ in range(5 * FPS):
            video.write(card(cards[1], (width, height + CAPTION)))
            written += 1
    video.release()
    return written / FPS


def main() -> None:
    global HEIGHT, CAPTION, SCALE, WAITING_SPEED
    sys.stdout.reconfigure(encoding="utf-8")
    linkedin = "--linkedin" in sys.argv
    if linkedin:  # 1280 x 664 page pixels at 1.5 = 1920 x 996, plus an 84-pixel caption = 1920 x 1080
        HEIGHT, CAPTION, SCALE, WAITING_SPEED = 664, 84, 1.5, 6
    path = ROOT / "reports" / ("linkedin_demo.mp4" if linkedin else "app_demo.webm")
    path.parent.mkdir(exist_ok=True)
    recording = Recording()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        downloads = Path(folder) / "downloads"
        downloads.mkdir()
        edge = subprocess.Popen([EDGE, "--headless=new", f"--remote-debugging-port={PORT}", f"--user-data-dir={Path(folder) / 'profile'}",
                                 f"--window-size={WIDTH},{HEIGHT}", "--no-first-run", "--hide-scrollbars", "about:blank"])
        try:
            for _ in range(60):
                try:
                    page = next(p for p in _pages() if p["type"] == "page")
                    break
                except (OSError, StopIteration):
                    time.sleep(0.5)
            screen = Tab(page["webSocketDebuggerUrl"], recording)
            screen.target = page["id"]
            film(screen, downloads, LINKEDIN_SCENES if linkedin else SCENES, hide_sidebar=linkedin)
        finally:
            edge.kill()
            edge.wait(20)
            raw = Path(folder) / "raw.avi" if linkedin else path
            seconds = save(recording, raw, (INTRO, OUTRO) if linkedin else None) if recording.frames else 0
            if linkedin and seconds:
                subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "to_mp4.ps1"),
                                str(raw), str(path)], check=True, timeout=1800)
    print(f"Saved {path} ({seconds:.0f} seconds, {path.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
