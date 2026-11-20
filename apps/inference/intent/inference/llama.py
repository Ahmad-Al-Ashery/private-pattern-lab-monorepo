"""Start, wait for, call, and stop CPU llama.cpp serve."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from openai import OpenAI

LLAMA_BIN = os.environ.get("LLAMA_BIN", "llama")
LLAMA_MODEL = os.environ.get("LLAMA_MODEL", "")
LLAMA_LORA = os.environ.get("LLAMA_LORA", "")
LLAMA_HOST = os.environ.get("LLAMA_HOST", "127.0.0.1")
LLAMA_PORT = int(os.environ.get("LLAMA_PORT", "8080"))
LLAMA_CTX = os.environ.get("LLAMA_CTX", "4096")
LLAMA_THREADS = os.environ.get("LLAMA_THREADS", "-1")
PID_FILE = Path(os.environ.get("LLAMA_PID_FILE", "/tmp/inference-llama.pid"))
LOG_FILE = Path(os.environ.get("LLAMA_LOG_FILE", "/tmp/inference-llama.log"))


def model_paths() -> tuple[Path, Path | None]:
    if not LLAMA_MODEL:
        raise SystemExit("LLAMA_MODEL must be a GGUF file path")
    model = Path(LLAMA_MODEL).expanduser()
    if not model.is_file() or model.suffix.lower() != ".gguf":
        raise SystemExit(f"LLAMA_MODEL must be a .gguf file, got {LLAMA_MODEL!r}")
    lora = None
    if LLAMA_LORA.strip():
        lora = Path(LLAMA_LORA).expanduser()
        if lora.is_dir():
            raise SystemExit(
                "LLAMA_LORA is a directory (PEFT checkpoint). "
                "Convert it with llama.cpp convert_lora_to_gguf.py and set "
                "LLAMA_LORA to the .gguf adapter."
            )
        if not lora.is_file() or lora.suffix.lower() != ".gguf":
            raise SystemExit(f"LLAMA_LORA must be a .gguf file, got {LLAMA_LORA!r}")
    return model.resolve(), lora.resolve() if lora is not None else None


def serve_command() -> list[str]:
    model, lora = model_paths()
    cmd = [
        LLAMA_BIN,
        "serve",
        "-m",
        str(model),
        "-ngl",
        "0",
        "-t",
        str(LLAMA_THREADS),
        "-c",
        str(LLAMA_CTX),
        "--host",
        LLAMA_HOST,
        "--port",
        str(LLAMA_PORT),
        "--jinja",
    ]
    if lora is not None:
        cmd.extend(["--lora", str(lora)])
    return cmd


def wait_ready(*, timeout: float = 180.0) -> None:
    urls = (
        f"http://{LLAMA_HOST}:{LLAMA_PORT}/health",
        f"http://{LLAMA_HOST}:{LLAMA_PORT}/v1/models",
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        for url in urls:
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
                    if resp.status == 200:
                        return
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                continue
        time.sleep(0.5)
    raise TimeoutError(f"llama serve not ready at {urls[0]}; see {LOG_FILE}")


def client() -> OpenAI:
    return OpenAI(
        base_url=f"http://{LLAMA_HOST}:{LLAMA_PORT}/v1",
        api_key="llamacpp",
    )


def generate(
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 192,
    temperature: float = 0.0,
    lora_id: int | None = None,
) -> str:
    """Chat completion. ``lora_id`` selects the adapter loaded by llama.cpp serve.

    The intent adapter is id 0. The mule adapter is id 1. When the server was
    started with ``--lora-init-without-apply``, a request that omits ``lora``
    leaves every adapter at scale 0.
    """

    if lora_id is None and os.environ.get("LLAMA_LORA_ID", "").strip():
        lora_id = int(os.environ["LLAMA_LORA_ID"])
    kwargs: dict[str, Any] = {}
    if lora_id is not None:
        kwargs["extra_body"] = {"lora": [{"id": lora_id, "scale": 1.0}]}
    response = client().chat.completions.create(
        model="local",
        messages=messages,
        max_tokens=max_tokens,
        temperature=max(temperature, 0.0),
        **kwargs,
    )
    return response.choices[0].message.content or ""


def parse_prediction(
    text: str, labels: tuple[str, ...]
) -> tuple[str | None, list[str], float | None, dict[str, float] | None, str]:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    obj: Any = None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, flags=re.S)
        if match:
            try:
                obj = json.loads(match.group(0))
            except json.JSONDecodeError:
                obj = None
    if not isinstance(obj, dict) or "label" not in obj:
        return None, [], None, None, text
    label = str(obj["label"]).strip()
    if label not in labels:
        mapped = None
        lowered = label.lower().replace(" ", "_").replace("-", "_")
        for candidate in labels:
            if candidate in lowered:
                mapped = candidate
                break
        label = mapped
    reason = _reason_codes(obj.get("reason"))
    confidence = obj.get("confidence")
    try:
        confidence_f = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence_f = None
    updates = obj.get("updates")
    if not isinstance(updates, dict):
        updates = None
    else:
        updates = {
            str(key): float(value)
            for key, value in updates.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
    return label, reason, confidence_f, updates, text


def _reason_codes(raw: Any) -> list[str]:
    """Reason-code strings from the model, as emitted. A bare string counts as one code."""

    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def stop_from_pidfile() -> None:
    if not PID_FILE.is_file():
        return
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except ValueError:
        PID_FILE.unlink(missing_ok=True)
        return
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        PID_FILE.unlink(missing_ok=True)
        return
    for _ in range(20):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.5)
    else:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
    PID_FILE.unlink(missing_ok=True)
