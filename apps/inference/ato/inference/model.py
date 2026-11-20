"""Load the graph-token LLM bundle on CPU and score analysed logins.

Same path as ``predict.py`` / ``graphtoken.training.score`` in the training project: the ``orig``
instruction, the ``<graph>`` placeholders replaced by the 23 graph tokens, and
score = logit(" Yes") - logit(" No") at the answer position. llama.cpp cannot serve this model, because
the graph tokens are embeddings rather than text.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path

import numpy as np
import torch
from peft import PeftModel
from safetensors.torch import load_file
from transformers import AutoTokenizer

from patternlab.ato.gnn.graph import GraphStore
from patternlab.ato.graphtoken.checkpoint import STRUCTURED_FILE, read_metadata
from patternlab.ato.graphtoken.constants import INSTRUCTION_BY_KEY
from patternlab.ato.graphtoken.dataset import Collator, PromptBank
from patternlab.ato.graphtoken.model import GraphTokenLLM, build_model, load_llm
from patternlab.ato.graphtoken.schema import Config, config_from_dict

logger = logging.getLogger(__name__)

BASE_MODEL = os.environ.get("ATO_BASE_MODEL", "")
DTYPE = os.environ.get("ATO_DTYPE", "float32")
EVAL_BATCH = int(os.environ.get("ATO_EVAL_BATCH", "16"))
THREADS = int(os.environ.get("ATO_THREADS", "0"))
RISK_BANDS = ((0.3, "low"), (0.5, "elevated"), (0.7, "high"), (math.inf, "critical"))


def autocast_dtype(cfg: Config):
    return {"bfloat16": torch.bfloat16, "float16": torch.float16}.get(cfg.llm.dtype)


def to_device(batch: dict, device) -> dict:
    return {k: v.to(device, non_blocking=True) if hasattr(v, "to") else v for k, v in batch.items()}


def forward(model: GraphTokenLLM, batch: dict, amp, drop: frozenset[str] = frozenset()):
    with torch.autocast("cuda" if batch["input_ids"].is_cuda else "cpu", dtype=amp or torch.float32, enabled=amp is not None):
        return model(batch["graph"], batch["input_ids"], batch["attention_mask"], batch["position_ids"],
                     batch["ato_ids"], batch["benign_ids"], drop)


def load(directory: Path, device=None) -> tuple[GraphTokenLLM, PromptBank, dict, Config]:
    """``graphtoken.checkpoint.load_checkpoint`` with the base LLM name and dtype taken from the env."""
    device = device or torch.device("cpu")
    if THREADS > 0:
        torch.set_num_threads(THREADS)
    metadata = read_metadata(directory)
    data = metadata["config"]
    data["llm"]["dtype"] = DTYPE
    if BASE_MODEL:
        data["llm"]["name"] = BASE_MODEL
    cfg = config_from_dict(data)
    logger.info("loading %s + LoRA from %s (%s, %s)", cfg.llm.name, directory, cfg.llm.dtype, device)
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
    return model.to(device).eval(), bank, metadata, cfg


@torch.no_grad()
def score(model: GraphTokenLLM, bank: PromptBank, cfg: Config, store: GraphStore, targets: np.ndarray,
          device=None) -> tuple[np.ndarray, np.ndarray]:
    """(score, label_mass) per target, the ``orig`` instruction with options in canonical order."""
    device = device or torch.device("cpu")
    prompt = bank.encode(INSTRUCTION_BY_KEY["orig"])
    collator = Collator(bank)
    amp = autocast_dtype(cfg)
    scores, masses = [], []
    for start in range(0, len(targets), EVAL_BATCH):
        ids = targets[start : start + EVAL_BATCH]
        graphs = [store.build(int(t)) for t in ids]
        batch = to_device(collator.batch(graphs, [prompt] * len(ids), ["orig"] * len(ids)), device)
        s, mass = forward(model, batch, amp)
        scores.append(s.float().cpu().numpy())
        masses.append(mass.float().cpu().numpy())
        logger.info("  scored %d / %d logins", min(start + EVAL_BATCH, len(targets)), len(targets))
    return np.concatenate(scores), np.concatenate(masses)


def probability(scores: np.ndarray, calibration: dict | None) -> np.ndarray:
    """Platt probability of the bundle's fold (balanced, 50/50 prior), or the raw verbalizer sigmoid."""
    a, b = (calibration["a"], calibration["b"]) if calibration else (1.0, 0.0)
    return 1.0 / (1.0 + np.exp(-(a * scores + b)))


def risk_band(p: float) -> str:
    return next(name for upper, name in RISK_BANDS if p < upper)
