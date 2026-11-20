"""Load ETL/prompts and build llama.cpp chat messages."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import patternlab.aml.etl as aml_etl
from patternlab.aml.etl.programmatic_reason import reason_codes_prompt

PROMPT_FILES = (
    "labels.json",
    "glossary.md",
    "rules.md",
    "system.md",
    "user.md",
    "reason_codes.json",
)
OUTPUT_JSON = (
    '{"label":"<LABEL>","reason":["<CODE>"],'
    '"confidence":0.0,"updates":{}}'
)
OUTPUT_JSON_USER = '{"label":"...","reason":["..."],"confidence":0.0,"updates":{}}'



@dataclass(frozen=True)
class PromptPack:
    labels: tuple[str, ...]
    hints: dict[str, str]
    glossary: str
    rules: str
    system_template: str
    user_template: str
    reason_codes: str


def _fill(template: str, values: dict[str, str]) -> str:
    text = template
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def resolve_prompts_dir(explicit: Path | None = None) -> Path:
    if explicit is not None:
        path = explicit.expanduser().resolve()
        if not path.is_dir():
            raise SystemExit(f"prompts dir not found: {path}")
        return path
    for path in (Path.cwd() / "prompts", Path(aml_etl.__file__).resolve().parent / "prompts"):
        if all((path / name).is_file() for name in PROMPT_FILES):
            return path
    raise SystemExit("patternlab.aml.etl prompts are missing the classifier prompt files")


def load_prompt_pack(prompts_dir: Path | None = None) -> PromptPack:
    root = resolve_prompts_dir(explicit=prompts_dir)
    spec = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    labels = tuple(str(name) for name in spec.get("labels") or ())
    hints = {
        str(key): str(value)
        for key, value in dict(spec.get("hints") or {}).items()
    }
    if not labels:
        raise SystemExit(f"{root / 'labels.json'} has no labels")
    return PromptPack(
        labels=labels,
        hints=hints,
        glossary=(root / "glossary.md").read_text(encoding="utf-8").strip(),
        rules=(root / "rules.md").read_text(encoding="utf-8").strip(),
        system_template=(root / "system.md").read_text(encoding="utf-8").strip(),
        user_template=(root / "user.md").read_text(encoding="utf-8").strip(),
        reason_codes=reason_codes_prompt(),
    )


def build_system_message(labels: tuple[str, ...], pack: PromptPack) -> str:
    label_hints = "\n".join(
        f"- {label}: {pack.hints.get(label, 'dataset-provided label')}"
        for label in labels
    )
    return _fill(
        pack.system_template,
        {
            "label_hints": label_hints,
            "glossary": pack.glossary,
            "rules": pack.rules,
            "output_json": OUTPUT_JSON,
            "label_csv": ", ".join(labels),
            "reason_codes": pack.reason_codes,
        },
    )


def user_prompt(payload: dict[str, Any], labels: tuple[str, ...], pack: PromptPack) -> str:
    return _fill(
        pack.user_template,
        {
            "label_list": "\n".join(f"- {label}" for label in labels),
            "input": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            "output_json": OUTPUT_JSON_USER,
        },
    )


def build_messages(
    record: dict[str, Any], pack: PromptPack
) -> list[dict[str, str]]:
    payload = {
        "input": record.get("input"),
        "graph_tokens": record.get("graph_tokens"),
        "entity_id": record.get("entity_id"),
        "trigger_id": record.get("trigger_id"),
    }
    return [
        {"role": "system", "content": build_system_message(pack.labels, pack)},
        {"role": "user", "content": user_prompt(payload, pack.labels, pack)},
    ]
