"""Training of one GTokenLLM per cross-validation fold, and batched scoring.

Schedule per fold:
  1. alignment   the first ``align_steps`` optimizer steps train only the graph tokenizer (LLM + LoRA frozen),
                 so graph tokens learn to "speak" the LLM's embedding language before the LLM adapts
  2. tuning      graph tokenizer and LoRA adapters are trained jointly
Each epoch draws ``epoch_size`` graphs (``pos_fraction`` ATO, hard benign logins over-sampled) and pairs every
graph with a random non-held-out instruction (original / rephrased / relabeled / reversed).
"""

from __future__ import annotations

import json
import logging
import math
import time

import numpy as np
import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader  # not PyG's: it would replace our Collator
from transformers import AutoTokenizer

from patternlab.ato.gnn.graph import ALL_EDGE_TYPES, NODE_DIMS, GraphStore
from patternlab.ato.gnn.training import epoch_sampler

from .checkpoint import fold_dir, save_checkpoint
from .dataset import Collator, InstructionGraphDataset, PromptBank
from .features import feature_groups
from .graph import subsample
from .model import GraphTokenLLM, add_lora, build_model, load_llm
from .output import weighted_ranking
from .schema import Config

log = logging.getLogger(__name__)


def autocast_dtype(cfg: Config):
    return {"bfloat16": torch.bfloat16, "float16": torch.float16}.get(cfg.llm.dtype)


def make_loader(store: GraphStore, ids: np.ndarray, bank: PromptBank, batch_size: int, workers: int, *,
                sampler=None, keys=None, mix=None, shuffle_options=False, drop_sessions=0.0, tab_noise=0.0,
                pin_memory=False) -> DataLoader:
    dataset = InstructionGraphDataset(store, ids, keys=keys, mix=mix, shuffle_options=shuffle_options,
                                      drop_sessions=drop_sessions, tab_noise=tab_noise)
    return DataLoader(
        dataset,
        batch_size=batch_size,
        sampler=sampler,
        shuffle=False,
        num_workers=workers,
        collate_fn=Collator(bank),
        persistent_workers=workers > 0,
        prefetch_factor=4 if workers > 0 else None,
        pin_memory=pin_memory,
    )


def to_device(batch: dict, device) -> dict:
    return {k: v.to(device, non_blocking=True) if hasattr(v, "to") else v for k, v in batch.items()}


def forward(model: GraphTokenLLM, batch: dict, amp, drop: frozenset[str] = frozenset()):
    with torch.autocast("cuda" if batch["input_ids"].is_cuda else "cpu", dtype=amp or torch.float32, enabled=amp is not None):
        return model(batch["graph"], batch["input_ids"], batch["attention_mask"], batch["position_ids"],
                     batch["ato_ids"], batch["benign_ids"], drop)


@torch.no_grad()
def score(model: GraphTokenLLM, loader: DataLoader, device, amp, drop: frozenset[str] = frozenset()) -> dict:
    """target id, instruction key, score (ATO logit margin) and label mass for every sample of the loader."""
    model.eval()
    out = {"target": [], "key": [], "score": [], "label_mass": []}
    for batch in loader:
        keys = batch["keys"]
        batch = to_device(batch, device)
        s, mass = forward(model, batch, amp, drop)
        out["target"].append(batch["graph"].target_id.cpu().numpy())
        out["key"] += keys
        out["score"].append(s.float().cpu().numpy())
        out["label_mass"].append(mass.float().cpu().numpy())
    return {k: (np.concatenate(v) if k != "key" else np.array(v)) for k, v in out.items()}


def _lr_lambda(total: int, warmup: float):
    warm = max(int(total * warmup), 1)

    def f(step: int) -> float:
        if step < warm:
            return (step + 1) / warm
        progress = (step - warm) / max(total - warm, 1)
        return 0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * min(progress, 1.0)))

    return f


def new_model(cfg: Config, store: GraphStore, device) -> tuple[GraphTokenLLM, PromptBank, dict]:
    tokenizer = AutoTokenizer.from_pretrained(cfg.llm.name)
    bank = PromptBank(tokenizer, n_graph_tokens=0)  # registers <graph>; token count is set below
    groups = feature_groups(store.feature_names)
    schema = {
        "node_dims": NODE_DIMS,
        "vocab_sizes": store.vocab_sizes,
        "edge_types": [list(e) for e in ALL_EDGE_TYPES],
        "feature_groups": groups,
        "feature_names": store.feature_names,
    }
    llm = add_lora(load_llm(cfg, tokenizer), cfg)
    model = build_model(cfg, llm, bank.graph_id, node_dims=NODE_DIMS, vocab_sizes=store.vocab_sizes,
                        edge_types=list(ALL_EDGE_TYPES), feature_groups=[idx for _, idx in groups])
    bank.n_graph_tokens = model.n_graph_tokens
    return model.to(device), bank, {**schema, "n_graph_tokens": model.n_graph_tokens}


def train_fold(cfg: Config, store: GraphStore, fold: int, device) -> dict:
    t = cfg.training
    torch.manual_seed(t.seed + fold)
    np.random.seed(t.seed + fold)
    model, bank, schema = new_model(cfg, store, device)
    trainable_llm = sum(p.numel() for p in model.llm.parameters() if p.requires_grad)
    log.info("fold %d: %d graph tokens per login, graph tokenizer %.2fM params, LoRA %.2fM params", fold,
             model.n_graph_tokens, sum(p.numel() for p in model.structured.parameters()) / 1e6, trainable_llm / 1e6)

    ids = store.fold_ids(fold)
    y_train = store.labels[ids["train"]]
    sampler = epoch_sampler(y_train, store.hard[ids["train"]], t.pos_fraction, t.hard_weight,
                            min(t.epoch_size, len(ids["train"])), t.seed + fold)
    pin = device.type == "cuda"
    train_loader = make_loader(store, ids["train"], bank, t.batch_size, t.num_workers, sampler=sampler,
                               mix=cfg.prompt.mix, shuffle_options=cfg.prompt.shuffle_options,
                               drop_sessions=t.drop_sessions, tab_noise=t.tab_noise, pin_memory=pin)
    monitor_ids, monitor_w = subsample(store, ids["val"], t.monitor_negatives, t.seed + fold)
    monitor_loader = make_loader(store, monitor_ids, bank, cfg.evaluation.batch_size, t.num_workers, keys=["orig"],
                                 pin_memory=pin)

    optimizer = torch.optim.AdamW(
        [
            {"params": list(model.structured.parameters()), "lr": t.lr_graph},
            {"params": [p for n, p in model.llm.named_parameters() if "lora_" in n], "lr": t.lr_llm},
        ],
        weight_decay=t.weight_decay,
    )
    steps_per_epoch = math.ceil(len(train_loader) / t.grad_accum)
    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, _lr_lambda(t.epochs * steps_per_epoch, t.warmup))
    amp = autocast_dtype(cfg)
    model.set_llm_trainable(t.align_steps == 0)

    out_dir = fold_dir(cfg, fold)
    history, best, step = [], -math.inf, 0
    for epoch in range(1, t.epochs + 1):
        model.train()
        running, seen, start = 0.0, 0, time.perf_counter()
        optimizer.zero_grad(set_to_none=True)
        for i, batch in enumerate(train_loader, 1):
            batch = to_device(batch, device)
            logit, _ = forward(model, batch, amp)
            loss = F.binary_cross_entropy_with_logits(logit.float(), batch["graph"].y)
            (loss / t.grad_accum).backward()
            running += loss.item() * len(logit)
            seen += len(logit)
            if i % t.grad_accum == 0 or i == len(train_loader):
                torch.nn.utils.clip_grad_norm_([p for g in optimizer.param_groups for p in g["params"]], t.max_grad_norm)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                step += 1
                if step == t.align_steps:
                    model.set_llm_trainable(True)
                    log.info("fold %d: alignment done after %d steps, LoRA unfrozen", fold, step)
            if i % 50 == 0:
                log.info("  fold %d epoch %d  batch %5d/%d  loss %.4f  %.0f graphs/s", fold, epoch, i,
                         len(train_loader), running / seen, seen / (time.perf_counter() - start))

        result = score(model, monitor_loader, device, amp)
        y = store.labels[result["target"]]
        w = monitor_w[np.searchsorted(monitor_ids, result["target"])]
        monitor = weighted_ranking(y, result["score"], w)
        record = {"fold": fold, "epoch": epoch, "step": step, "loss": running / max(seen, 1),
                  "label_mass": float(result["label_mass"].mean()), **monitor}
        history.append(record)
        log.info("fold %d epoch %d  loss %.4f  val(sub) roc_auc %.4f  pr_auc(weighted) %.4f  label mass %.3f",
                 fold, epoch, record["loss"], monitor["roc_auc"], monitor["pr_auc"], record["label_mass"])

        metadata = {"config": cfg.to_dict(), **schema, "fold": fold, "epoch": epoch, "step": step, "monitor": record}
        save_checkpoint(model, bank.tokenizer, out_dir / "last", metadata)
        score_value = monitor["pr_auc"] if not np.isnan(monitor["pr_auc"]) else -record["loss"]
        if score_value > best:
            best = score_value
            save_checkpoint(model, bank.tokenizer, out_dir / "best", metadata)

    (out_dir / "history.json").write_text(json.dumps(history, indent=2))
    del model, optimizer
    torch.cuda.empty_cache()
    return {"fold": fold, "history": history}
