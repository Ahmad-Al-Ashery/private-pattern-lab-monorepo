"""GPU training and evaluation for the account call plus a generated verdict."""

from __future__ import annotations

import math
import random
from pathlib import Path
from typing import Any

import numpy as np
import torch
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    balanced_accuracy_score,
    f1_score,
    roc_auc_score,
)
from torch.nn import functional as F
from torch.utils.data import DataLoader
from tqdm import tqdm
from transformers import get_cosine_schedule_with_warmup

from .checkpoint import save_checkpoint
from .constants import MAX_GENERATION_TOKENS
from .dataset import AccountDataset, collate_accounts
from .features import FeatureStats
from .model import GraphTokenClassifier
from .output import default_score, target_text
from .schema import ParsedExample, load_jsonl


def require_cuda() -> torch.device:
    if not torch.cuda.is_available():
        raise RuntimeError(
            "CUDA GPU is required but torch.cuda.is_available() is false. "
            "Install a CUDA-enabled PyTorch build and run on a GPU host."
        )
    return torch.device("cuda", torch.cuda.current_device())


def set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)


def move_batch(batch: dict[str, Any], device: torch.device) -> dict[str, Any]:
    return {
        **batch,
        "graph": batch["graph"].to(device, non_blocking=True),
        "features": batch["features"].to(device, non_blocking=True),
        "feature_present": batch["feature_present"].to(device, non_blocking=True),
        "calls": batch["calls"].to(device, non_blocking=True),
    }


def encode_generation_targets(
    tokenizer,
    calls: list[str],
    marks: list[list[str]],
    scores: list[float | None],
    device: torch.device,
    max_length: int = MAX_GENERATION_TOKENS,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    eos_id = tokenizer.eos_token_id
    pad_id = tokenizer.pad_token_id
    encoded: list[list[int]] = []
    for call, mark_list, score in zip(calls, marks, scores):
        value = default_score(call) if score is None else float(score)
        token_ids = tokenizer(
            target_text(call, mark_list, value), add_special_tokens=False
        )["input_ids"]
        token_ids = token_ids[: max_length - 1] + [eos_id]
        encoded.append(token_ids)
    max_len = max(len(token_ids) for token_ids in encoded)
    input_ids = []
    attention_mask = []
    for token_ids in encoded:
        pad = max_len - len(token_ids)
        input_ids.append(token_ids + [pad_id] * pad)
        attention_mask.append([1] * len(token_ids) + [0] * pad)
    ids = torch.tensor(input_ids, dtype=torch.long, device=device)
    mask = torch.tensor(attention_mask, dtype=torch.long, device=device)
    generation_labels = ids.masked_fill(mask == 0, -100)
    return ids, mask, generation_labels


def class_weights(examples: list[ParsedExample], call_to_id: dict[str, int]) -> torch.Tensor:
    counts = np.zeros(len(call_to_id), dtype=np.float64)
    for example in examples:
        counts[call_to_id[example.call]] += 1
    if np.any(counts == 0):
        raise ValueError("Every configured call must occur in the training split")
    weights = len(examples) / (len(call_to_id) * counts)
    weights = np.clip(weights, 0.25, 8.0)
    # Average example weight is 1, so the class loss keeps its scale next to generation.
    weights /= float((weights * counts).sum() / counts.sum())
    return torch.tensor(weights, dtype=torch.float32)


def weighted_call_loss(
    logits: torch.Tensor, calls: torch.Tensor, weights: torch.Tensor | None
) -> torch.Tensor:
    """Per-example class weights averaged over the batch.

    ``F.cross_entropy(weight=...)`` divides by the weights present in each batch. With
    two accounts per batch that cancels most of the weighting, so a mule counted for
    about twice a not_mule instead of the intended ratio.
    """

    return F.cross_entropy(logits, calls, weight=weights, reduction="none").mean()


@torch.no_grad()
def evaluate_loader(
    model: GraphTokenClassifier,
    loader: DataLoader,
    device: torch.device,
    loss_weights: torch.Tensor | None = None,
    mule_id: int | None = None,
) -> dict[str, float]:
    """Score the class head on verdict.call only. Generated marks are not scored.

    With ``mule_id`` the mule probability is also ranked: ``roc_auc`` and
    ``average_precision`` do not depend on the 0.5 cut that argmax applies.
    """
    model.eval()
    losses: list[float] = []
    targets: list[int] = []
    predictions: list[int] = []
    mule_probabilities: list[float] = []
    for batch in tqdm(loader, desc="evaluate", leave=False):
        batch = move_batch(batch, device)
        logits = model(batch).float()
        loss = weighted_call_loss(logits, batch["calls"], loss_weights)
        losses.append(float(loss))
        targets.extend(batch["calls"].cpu().tolist())
        predictions.extend(logits.argmax(dim=-1).cpu().tolist())
        if mule_id is not None:
            mule_probabilities.extend(torch.softmax(logits, dim=-1)[:, mule_id].cpu().tolist())
    metrics = {
        "loss": float(np.mean(losses)),
        "accuracy": float(accuracy_score(targets, predictions)),
        "balanced_accuracy": float(balanced_accuracy_score(targets, predictions)),
        "macro_f1": float(f1_score(targets, predictions, average="macro", zero_division=0)),
    }
    is_mule = [target == mule_id for target in targets]
    if mule_id is not None and 0 < sum(is_mule) < len(is_mule):
        metrics["roc_auc"] = float(roc_auc_score(is_mule, mule_probabilities))
        metrics["average_precision"] = float(
            average_precision_score(is_mule, mule_probabilities)
        )
    return metrics


def make_loader(
    examples: list[ParsedExample],
    stats: FeatureStats,
    call_to_id: dict[str, int],
    batch_size: int,
    num_workers: int,
    shuffle: bool,
    allow_unlabeled: bool = False,
) -> DataLoader:
    dataset = AccountDataset(examples, stats, call_to_id, allow_unlabeled=allow_unlabeled)
    return DataLoader(
        dataset,
        batch_size=batch_size,
        shuffle=shuffle,
        num_workers=num_workers,
        pin_memory=True,
        persistent_workers=num_workers > 0,
        collate_fn=collate_accounts,
    )


def train_from_config(config: dict[str, Any], project_root: Path) -> None:
    device = require_cuda()
    seed = int(config.get("seed", 42))
    set_seed(seed)
    data_config = config["data"]
    training_config = config["training"]
    data_directory = project_root / data_config.get("directory", "data")
    train_examples = load_jsonl(data_directory / data_config["train_file"])
    validation_examples = load_jsonl(data_directory / data_config["validation_file"])

    calls = sorted({example.call for example in train_examples})
    call_to_id = {call: index for index, call in enumerate(calls)}
    id_to_call = {index: call for call, index in call_to_id.items()}
    unknown = sorted({example.call for example in validation_examples} - set(call_to_id))
    if unknown:
        raise ValueError(f"Validation has unseen calls: {unknown}")
    feature_stats = FeatureStats.fit(train_examples)
    batch_size = int(training_config.get("batch_size", 2))
    num_workers = int(data_config.get("num_workers", 2))
    train_loader = make_loader(
        train_examples, feature_stats, call_to_id, batch_size, num_workers, True
    )
    validation_loader = make_loader(
        validation_examples, feature_stats, call_to_id, batch_size, num_workers, False
    )

    model = GraphTokenClassifier(config["model"], num_classes=len(call_to_id))
    model.train()
    model.llm.print_trainable_parameters()
    trainable_parameters = [parameter for parameter in model.parameters() if parameter.requires_grad]
    optimizer = torch.optim.AdamW(
        trainable_parameters,
        lr=float(training_config.get("learning_rate", 2e-4)),
        weight_decay=float(training_config.get("weight_decay", 0.01)),
    )
    accumulation = int(training_config.get("gradient_accumulation_steps", 8))
    epochs = int(training_config.get("epochs", 5))
    updates_per_epoch = math.ceil(len(train_loader) / accumulation)
    total_updates = max(updates_per_epoch * epochs, 1)
    scheduler = get_cosine_schedule_with_warmup(
        optimizer,
        num_warmup_steps=max(int(total_updates * 0.05), 1),
        num_training_steps=total_updates,
    )
    weights = None
    if training_config.get("class_weighting", "balanced") == "balanced":
        weights = class_weights(train_examples, call_to_id).to(device)
    scaler = torch.amp.GradScaler("cuda", enabled=model.compute_dtype == torch.float16)
    generation_loss_weight = float(training_config.get("generation_loss_weight", 1.0))
    max_generation_tokens = int(
        config["model"].get("max_new_tokens", training_config.get("max_new_tokens", MAX_GENERATION_TOKENS))
    )

    output_directory = project_root / training_config.get("output_directory", "models")
    output_directory.mkdir(parents=True, exist_ok=True)
    # Argmax macro-F1 stays flat while mules sit below 0.5. Ranking keeps moving.
    selection_metric = str(training_config.get("selection_metric", "average_precision"))
    best_score = -1.0
    patience = int(training_config.get("early_stopping_patience", 2))
    stale_epochs = 0
    optimizer.zero_grad(set_to_none=True)
    for epoch in range(1, epochs + 1):
        model.train()
        progress = tqdm(train_loader, desc=f"epoch {epoch}/{epochs}")
        for step, batch in enumerate(progress, 1):
            batch = move_batch(batch, device)
            gold_calls = [id_to_call[int(call_id)] for call_id in batch["calls"].tolist()]
            target_ids, target_mask, generation_labels = encode_generation_targets(
                model.tokenizer,
                gold_calls,
                batch["marks"],
                batch["scores"],
                device,
                max_generation_tokens,
            )
            with torch.autocast(device_type="cuda", dtype=model.compute_dtype):
                logits, generation_loss = model.forward_train(
                    batch, target_ids, target_mask, generation_labels
                )
                class_loss = weighted_call_loss(logits, batch["calls"], weights)
                loss = class_loss + generation_loss_weight * generation_loss
                scaled_loss = loss / accumulation
            scaler.scale(scaled_loss).backward()
            if step % accumulation == 0 or step == len(train_loader):
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(
                    trainable_parameters,
                    float(training_config.get("max_gradient_norm", 1.0)),
                )
                scaler.step(optimizer)
                scaler.update()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
            progress.set_postfix(
                loss=f"{float(loss):.4f}",
                cls=f"{float(class_loss):.4f}",
                gen=f"{float(generation_loss):.4f}",
            )

        metrics = evaluate_loader(
            model, validation_loader, device, weights, call_to_id.get("mule")
        )
        print(f"validation epoch={epoch}: {metrics}")
        save_checkpoint(
            model, output_directory / "last", config["model"], call_to_id, feature_stats, metrics
        )
        score = metrics.get(selection_metric, metrics["macro_f1"])
        if score > best_score:
            best_score = score
            stale_epochs = 0
            save_checkpoint(
                model, output_directory / "best", config["model"], call_to_id, feature_stats, metrics
            )
        else:
            stale_epochs += 1
            if stale_epochs >= patience:
                print(f"Early stopping after {epoch} epochs")
                break
