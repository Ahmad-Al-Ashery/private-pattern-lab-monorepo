"""Checkpoint layout (one directory per fold and selection, e.g. ``models/fold0/last``):

    adapter/                          LoRA adapter (peft)
    tokenizer/                        LLM tokenizer incl. the ``<graph>`` placeholder token
    structured_modules.safetensors    graph encoder + feature tokenizer + graph tokenizer
    metadata.json                     run config, graph schema, fold, epoch, monitoring metrics
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from peft import PeftModel
from safetensors.torch import load_file, save_file
from transformers import AutoTokenizer

from .dataset import PromptBank
from .model import GraphTokenLLM, build_model, load_llm
from .schema import Config, config_from_dict

STRUCTURED_FILE = "structured_modules.safetensors"
METADATA_FILE = "metadata.json"


def fold_dir(cfg: Config, fold: int) -> Path:
    return cfg.path(cfg.output.models_dir) / f"fold{fold}"


def save_checkpoint(model: GraphTokenLLM, tokenizer, directory: Path, metadata: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    model.llm.save_pretrained(directory / "adapter", save_embedding_layers=False)  # embeddings are never changed
    tokenizer.save_pretrained(directory / "tokenizer")
    state = {k: v.detach().float().cpu().contiguous() for k, v in model.structured.state_dict().items()}
    save_file(state, str(directory / STRUCTURED_FILE))
    (directory / METADATA_FILE).write_text(json.dumps({**metadata, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2))


def read_metadata(directory: Path) -> dict:
    return json.loads((directory / METADATA_FILE).read_text())


def load_checkpoint(directory: Path, device) -> tuple[GraphTokenLLM, PromptBank, dict]:
    metadata = read_metadata(directory)
    cfg = config_from_dict(metadata["config"])
    tokenizer = AutoTokenizer.from_pretrained(directory / "tokenizer")
    llm = PeftModel.from_pretrained(load_llm(cfg, tokenizer), directory / "adapter")
    bank = PromptBank(tokenizer, n_graph_tokens=metadata["n_graph_tokens"])
    model = build_model(
        cfg,
        llm,
        bank.graph_id,
        node_dims=metadata["node_dims"],
        vocab_sizes=metadata["vocab_sizes"],
        edge_types=[tuple(e) for e in metadata["edge_types"]],
        feature_groups=[idx for _, idx in metadata["feature_groups"]],
    )
    model.structured.load_state_dict(load_file(str(directory / STRUCTURED_FILE)))
    return model.to(device).eval(), bank, metadata
