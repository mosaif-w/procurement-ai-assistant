"""Runs a private copy of Ollama that uses the laptop's built-in graphics unit.

Ollama ignores built-in graphics by default. On the development laptop, turning it
on made the model read about 3 times faster. The settings apply only to this copy,
on its own port, so a normal Ollama installation is not changed.
"""

import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx

HOST = "127.0.0.1:11435"
URL = f"http://{HOST}"
SETTINGS = {"OLLAMA_HOST": HOST, "OLLAMA_VULKAN": "1", "OLLAMA_IGPU_ENABLE": "1",
            "OLLAMA_MAX_LOADED_MODELS": "1", "OLLAMA_NUM_PARALLEL": "1"}


def is_running() -> bool:
    try:
        return httpx.get(f"{URL}/api/version", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def _find_ollama() -> str:
    default = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    found = shutil.which("ollama") or (str(default) if default.exists() else None)
    if not found:
        raise ConnectionError("Ollama is not installed")
    return found


def ensure_running(wait_seconds: int = 40) -> str:
    """Start the private copy if needed and return its address. It stays on between questions."""
    if is_running():
        return URL
    subprocess.Popen([_find_ollama(), "serve"], env={**os.environ, **SETTINGS}, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if is_running():
            return URL
        time.sleep(0.5)
    raise ConnectionError("the local AI server did not start")
