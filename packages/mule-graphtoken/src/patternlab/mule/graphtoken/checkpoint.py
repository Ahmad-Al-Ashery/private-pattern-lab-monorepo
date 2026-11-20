"""Save and reload a LoRA adapter plus the structured account modules."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import torch
from safetensors.torch import load_file, save_file

from .features import FeatureStats
from .model import GraphTokenClassifier


def save_checkpoint(
    model: GraphTokenClassifier,
    destination: str | Path,
    model_config: dict[str, Any],
    call_to_id: dict[str, int],
    feature_stats: FeatureStats,
    metrics: dict[str, float],
) -> None:
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    model.llm.save_pretrained(destination / "adapter", safe_serialization=True)
    model.tokenizer.save_pretrained(destination / "tokenizer")
    custom_state = {
        key: value.detach().cpu().contiguous()
        for key, value in model.state_dict().items()
        if not key.startswith("llm.") and key != "prompt_ids"
    }
    save_file(custom_state, destination / "structured_modules.safetensors")
    metadata = {
        "model_config": model_config,
        "call_to_id": call_to_id,
        "feature_stats": asdict(feature_stats),
        "metrics": metrics,
        "objective": "class_weighted_cross_entropy_and_json_generation",
        "generated_targets": ["call", "marks", "score"],
    }
    (destination / "metadata.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8"
    )


def load_checkpoint(
    checkpoint: str | Path,
) -> tuple[GraphTokenClassifier, dict[str, int], FeatureStats, dict]:
    checkpoint = Path(checkpoint)
    metadata = json.loads((checkpoint / "metadata.json").read_text(encoding="utf-8"))
    call_to_id = {key: int(value) for key, value in metadata["call_to_id"].items()}
    feature_stats = FeatureStats(**metadata["feature_stats"])
    model = GraphTokenClassifier(
        metadata["model_config"],
        num_classes=len(call_to_id),
        adapter_path=checkpoint / "adapter",
    )
    state = load_file(
        checkpoint / "structured_modules.safetensors",
        device=f"cuda:{torch.cuda.current_device()}",
    )
    missing, unexpected = model.load_state_dict(state, strict=False)
    non_llm_missing = [key for key in missing if not key.startswith("llm.")]
    if non_llm_missing or unexpected:
        raise RuntimeError(
            f"Structured checkpoint mismatch: missing={non_llm_missing}, unexpected={unexpected}"
        )
    return model, call_to_id, feature_stats, metadata
