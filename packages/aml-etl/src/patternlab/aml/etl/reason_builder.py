"""LLM gold-reason builder. Codes from the fixed vocabulary, not prose."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from .forest_to_text import forest_to_text
from .programmatic_reason import (
    build_reason as programmatic_reason,
    reason_codes_prompt,
    supported_code_ids,
    vocabulary_ids,
)

logger = logging.getLogger(__name__)

# Secrets live in env/<app>.env at the repo root; run.py and run.sh export it.
_ENV_FILE = os.environ.get("PATTERNLAB_ENV_FILE")
if _ENV_FILE:
    load_dotenv(_ENV_FILE)
load_dotenv()

PROMPT_DIR_NAME = "prompts"
REASON_SYSTEM_FILE = "reason_system.md"
DEFAULT_OPENAI_MODEL = "gpt-5.6-luna"
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"
DEFAULT_OLLAMA_MODEL = "qwen3:14b"
DEFAULT_OLLAMA_BASE_URL = "http://10.10.10.2:11434"
OLLAMA_NUM_CTX = 8192
REASON_PROVIDERS = frozenset({"openai", "gemini", "ollama"})


class ReasonResponse(BaseModel):
    reason: list[str] = Field(
        description="Reason-code ids from the fixed vocabulary, and no other text"
    )


def build_reason(
    record: dict[str, Any],
    *,
    provider: str | None = None,
    model: str | None = None,
) -> list[str]:
    """Return reason-code ids for a labeled JSONL record."""

    chain = _reason_chain(provider=provider, model=model)
    payload = _user_payload(record)
    result = chain.invoke({"user_input": payload})
    raw = result.get("reason") if isinstance(result, dict) else getattr(result, "reason", [])
    codes = _accepted_codes(raw, record)
    if codes:
        return codes
    logger.warning("LLM reason had no vocabulary codes; using programmatic codes")
    return programmatic_reason(record)


def _accepted_codes(raw: Any, record: dict[str, Any]) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    allowed = set(vocabulary_ids())
    order = {code_id: index for index, code_id in enumerate(vocabulary_ids())}
    inp = record.get("input") or {}
    supported = set(supported_code_ids(inp))
    kept: list[str] = []
    for item in raw:
        code = str(item).strip()
        if not code:
            continue
        if code not in allowed:
            logger.warning("dropped reason code outside vocabulary: %s", code)
            continue
        if code not in supported:
            logger.warning("dropped reason code the features do not support: %s", code)
            continue
        if code not in kept:
            kept.append(code)
    kept.sort(key=lambda code: order[code])
    return kept


_chains: dict[tuple[str, str, str], Any] = {}


def _reason_chain(*, provider: str | None = None, model: str | None = None):
    resolved_provider, resolved_model = _resolve_llm(provider, model)
    base = _ollama_openai_base_url() if resolved_provider == "ollama" else ""
    key = (resolved_provider, resolved_model, base)
    cached = _chains.get(key)
    if cached is not None:
        return cached
    try:
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_core.output_parsers import JsonOutputParser
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise ImportError(
            "LLM reasons need langchain-openai, langchain-core, and pydantic. "
            "pip install -r ETL/requirements.txt"
        ) from exc

    parser = JsonOutputParser(pydantic_object=ReasonResponse)
    system = _reason_system_prompt().replace(
        "{output_json}", parser.get_format_instructions()
    )
    llm = _chat_model(resolved_provider, resolved_model, ChatOpenAI)

    class _Chain:
        def invoke(self, values: dict[str, str]) -> Any:
            raw = llm.invoke(
                [
                    SystemMessage(content=system),
                    HumanMessage(content=values["user_input"]),
                ]
            )
            content = raw.content if hasattr(raw, "content") else str(raw)
            return parser.parse(content)

    built = _Chain()
    _chains[key] = built
    return built


def _resolve_llm(provider: str | None, model: str | None) -> tuple[str, str]:
    name = (provider or os.getenv("REASON_PROVIDER") or "openai").strip().lower()
    if name not in REASON_PROVIDERS:
        raise ValueError("reason provider must be 'openai', 'gemini', or 'ollama'")
    chosen = (model or "").strip() or None
    if chosen is None and name == "gemini":
        chosen = os.getenv("REASON_MODEL") or DEFAULT_GEMINI_MODEL
    elif chosen is None and name == "ollama":
        chosen = os.getenv("REASON_MODEL") or DEFAULT_OLLAMA_MODEL
    elif chosen is None:
        chosen = os.getenv("REASON_MODEL") or DEFAULT_OPENAI_MODEL
    if name == "openai" and chosen.lower().startswith("gemini"):
        name = "gemini"
    if name == "gemini" and chosen.lower().startswith("gpt-"):
        chosen = DEFAULT_GEMINI_MODEL
    return name, chosen


def _chat_model(provider: str, model: str, chat_openai: Any) -> Any:
    if provider == "gemini":
        api_key = _gemini_api_key()
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
        except ImportError as exc:
            raise ImportError(
                "Gemini reasons need langchain-google-genai. "
                "pip install langchain-google-genai"
            ) from exc
        return ChatGoogleGenerativeAI(
            model=model,
            google_api_key=api_key,
            temperature=0.1,
        )
    if provider == "ollama":
        return chat_openai(
            model=model,
            base_url=_ollama_openai_base_url(),
            api_key=os.getenv("OLLAMA_API_KEY") or "ollama",
            temperature=0.1,
            extra_body={
                "think": False,
                "format": "json",
                "options": {"num_ctx": OLLAMA_NUM_CTX, "temperature": 0.1},
            },
        )
    return chat_openai(model=model, temperature=0.1)


def _ollama_openai_base_url() -> str:
    raw = (
        os.getenv("OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_HOST")
        or DEFAULT_OLLAMA_BASE_URL
    )
    url = (raw or "").strip().rstrip("/")
    if not url:
        url = DEFAULT_OLLAMA_BASE_URL.rstrip("/")
    if "://" not in url:
        url = f"http://{url}"
    if url.endswith("/v1"):
        return url
    return f"{url}/v1"


def _gemini_api_key() -> str:
    raw = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or os.getenv(
        "GEMINI_API_KE"
    )
    key = (raw or "").strip().strip('"').strip("'")
    if not key:
        raise RuntimeError(
            "Gemini reasons need GEMINI_API_KEY in env/training.env or the environment"
        )
    return key


def _reason_system_prompt() -> str:
    root = _prompts_dir()
    spec = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    hints = spec.get("hints") or {}
    label_hints = json.dumps(
        {"labels": spec.get("labels") or [], "hints": hints},
        ensure_ascii=False,
        indent=2,
    )
    glossary = (root / "glossary.md").read_text(encoding="utf-8").strip()
    rules = (root / "rules.md").read_text(encoding="utf-8").strip()
    template = (root / REASON_SYSTEM_FILE).read_text(encoding="utf-8").strip()
    return (
        template.replace("{label_hints}", label_hints)
        .replace("{glossary}", glossary)
        .replace("{rules}", rules)
        .replace("{reason_codes}", reason_codes_prompt())
    )


def _prompts_dir() -> Path:
    here = Path(__file__).resolve().parent / PROMPT_DIR_NAME
    cwd = Path.cwd() / PROMPT_DIR_NAME
    for path in (cwd, here):
        if (path / REASON_SYSTEM_FILE).is_file() and (path / "labels.json").is_file():
            return path
    raise FileNotFoundError(
        f"Reason prompts not found in {cwd} or {here} "
        f"(need {REASON_SYSTEM_FILE} and labels.json)"
    )


def _user_payload(record: dict[str, Any]) -> str:
    inp = dict(record.get("input") or {})
    tx = dict(inp.get("tx") or {})
    out = record.get("output") or {}
    tx["inflow_chain"] = _inflow_chain_text(tx.get("inflow_chain"))
    payload = {
        "w": inp.get("w"),
        "tx": tx,
        "trigger": inp.get("trigger"),
        "output": {
            "label": out.get("label"),
            "confidence": out.get("confidence"),
            "updates": out.get("updates") or {},
        },
    }
    return json.dumps(payload, ensure_ascii=False, default=str)


def _inflow_chain_text(forest: Any) -> str:
    if not forest:
        return ""
    if isinstance(forest, str):
        text = forest.strip()
        if not text or text == "[]":
            return ""
        if not text.startswith("["):
            return text
        try:
            forest = json.loads(text)
        except json.JSONDecodeError:
            return text
    try:
        return forest_to_text(forest)
    except (TypeError, ValueError):
        return ""
