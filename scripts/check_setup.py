"""Step 1 check: are the local AI model, tool calling and OCR working?"""

import time

import numpy as np
import ollama
from PIL import Image, ImageDraw, ImageFont

MODEL = "qwen3:4b-instruct"


def check_tool_calling() -> None:
    """The model should ask for the SQL tool instead of inventing a total."""
    tool = {
        "type": "function",
        "function": {
            "name": "relational_sql_query",
            "description": "Run a read-only SQL query on the invoices table "
            "(columns: vendor, invoice_date, total).",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string"}},
                "required": ["sql"],
            },
        },
    }
    for label in ("first run (loads model)", "second run"):
        start = time.perf_counter()
        reply = ollama.chat(
            model=MODEL,
            messages=[{"role": "user", "content": "What is our total spend with Acme?"}],
            tools=[tool],
            think=False,
            options={"temperature": 0, "num_ctx": 4096},
        )
        seconds = time.perf_counter() - start
        speed = reply.eval_count / (reply.eval_duration / 1e9)
        print(f"[LLM] {label}: {seconds:.1f}s, {speed:.1f} tokens/s")
        print(f"      tool calls: {reply.message.tool_calls}")
        print(f"      text: {reply.message.content!r}")


def check_ocr() -> None:
    """Text drawn as a picture must come back as text."""
    from rapidocr import RapidOCR

    image = Image.new("RGB", (900, 260), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("arial.ttf", 36)
    draw.text((40, 40), "INVOICE INV-2026-0042", fill="black", font=font)
    draw.text((40, 110), "Vendor: Acme Corp.", fill="black", font=font)
    draw.text((40, 180), "Total: 12,450.75 AED", fill="black", font=font)
    engine = RapidOCR()
    start = time.perf_counter()
    result = engine(np.array(image))
    print(f"[OCR] {time.perf_counter() - start:.1f}s -> {result.txts}")


if __name__ == "__main__":
    check_tool_calling()
    check_ocr()
