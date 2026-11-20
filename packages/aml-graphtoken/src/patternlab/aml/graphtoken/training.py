"""GPU training/evaluation utilities for label classification plus JSON generation."""

from __future__ import annotations

import math
import random
from pathlib import Path
from typing import Any

import numpy as np
import torch
from sklearn.metrics import accuracy_score, balanced_accuracy_score, f1_score
from torch.nn import functional as F
from torch.utils.data import DataLoader
from tqdm import tqdm
from transformers import get_cosine_schedule_with_warmup

from .checkpoint import save_checkpoint
from .constants import MAX_GENERATION_TOKENS
from .dataset import GraphTokenDataset, Vocabularies, collate_graph_token_batch
from .features import FeatureStats
from .model import GraphTokenClassifier
from .output import default_confidence, target_text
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
        "trigger_type": batch["trigger_type"].to(device, non_blocking=True),
        "trigger_category": batch["trigger_category"].to(device, non_blocking=True),
        "labels": batch["labels"].to(device, non_blocking=True),
    }


def encode_generation_targets(
    tokenizer,
    labels: list[str],
    reasons: list[list[str]],
    confidences: list[float | None],
    device: torch.device,
    max_length: int = MAX_GENERATION_TOKENS,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    eos_id = tokenizer.eos_token_id
    pad_id = tokenizer.pad_token_id
    encoded: list[list[int]] = []
    for label, reason, confidence in zip(labels, reasons, confidences):
        score = default_confidence(label) if confidence is None else float(confidence)
        token_ids = tokenizer(
            target_text(label, reason, score), add_special_tokens=False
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


def class_weights(
    examples: list[ParsedExample], label_to_id: dict[str, int]
) -> torch.Tensor:
    counts = np.zeros(len(label_to_id), dtype=np.float64)
    for example in examples:
        counts[label_to_id[example.label]] += 1
    if np.any(counts == 0):
        raise ValueError("Every configured class must occur in the training split")
    weights = len(examples) / (len(label_to_id) * counts)
    weights = np.clip(weights, 0.25, 8.0)
    weights /= weights.mean()
    return torch.tensor(weights, dtype=torch.float32)


@torch.no_grad()
def evaluate_loader(
    model: GraphTokenClassifier,
    loader: DataLoader,
    device: torch.device,
    loss_weights: torch.Tensor | None = None,
) -> dict[str, float]:
    """Score the class head on `output.label` only. Generation is not evaluated."""
    model.eval()
    losses: list[float] = []
    targets: list[int] = []
    predictions: list[int] = []
    for batch in tqdm(loader, desc="evaluate", leave=False):
        batch = move_batch(batch, device)
        logits = model(batch)
        loss = F.cross_entropy(logits, batch["labels"], weight=loss_weights)
        losses.append(float(loss))
        targets.extend(batch["labels"].cpu().tolist())
        predictions.extend(logits.argmax(dim=-1).cpu().tolist())
    return {
        "loss": float(np.mean(losses)),
        "accuracy": float(accuracy_score(targets, predictions)),
        "balanced_accuracy": float(balanced_accuracy_score(targets, predictions)),
        "macro_f1": float(
            f1_score(targets, predictions, average="macro", zero_division=0)
        ),
    }


def make_loader(
    examples: list[ParsedExample],
    stats: FeatureStats,
    vocabs: Vocabularies,
    label_to_id: dict[str, int],
    batch_size: int,
    num_workers: int,
    shuffle: bool,
    allow_unlabeled: bool = False,
) -> DataLoader:
    dataset = GraphTokenDataset(
        examples, stats, vocabs, label_to_id, allow_unlabeled=allow_unlabeled
    )
    return DataLoader(
        dataset,
        batch_size=batch_size,
        shuffle=shuffle,
        num_workers=num_workers,
        pin_memory=True,
        persistent_workers=num_workers > 0,
        collate_fn=collate_graph_token_batch,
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

    labels = sorted({example.label for example in train_examples})
    label_to_id = {label: index for index, label in enumerate(labels)}
    id_to_label = {index: label for label, index in label_to_id.items()}
    unknown_validation_labels = sorted(
        {example.label for example in validation_examples} - set(label_to_id)
    )
    if unknown_validation_labels:
        raise ValueError(f"Validation has unseen labels: {unknown_validation_labels}")
    feature_stats = FeatureStats.fit(train_examples)
    vocabularies = Vocabularies.fit(train_examples)
    batch_size = int(training_config.get("batch_size", 2))
    num_workers = int(data_config.get("num_workers", 2))
    train_loader = make_loader(
        train_examples,
        feature_stats,
        vocabularies,
        label_to_id,
        batch_size,
        num_workers,
        True,
    )
    validation_loader = make_loader(
        validation_examples,
        feature_stats,
        vocabularies,
        label_to_id,
        batch_size,
        num_workers,
        False,
    )

    model = GraphTokenClassifier(
        config["model"],
        num_classes=len(label_to_id),
        trigger_type_count=len(vocabularies.trigger_types),
        trigger_category_count=len(vocabularies.trigger_categories),
    )
    model.train()
    model.llm.print_trainable_parameters()
    trainable_parameters = [
        parameter for parameter in model.parameters() if parameter.requires_grad
    ]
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
        weights = class_weights(train_examples, label_to_id).to(device)
    scaler = torch.amp.GradScaler("cuda", enabled=model.compute_dtype == torch.float16)
    generation_loss_weight = float(training_config.get("generation_loss_weight", 1.0))
    max_generation_tokens = int(
        config["model"].get(
            "max_new_tokens",
            training_config.get("max_new_tokens", MAX_GENERATION_TOKENS),
        )
    )

    output_directory = project_root / training_config.get("output_directory", "models")
    output_directory.mkdir(parents=True, exist_ok=True)
    best_macro_f1 = -1.0
    patience = int(training_config.get("early_stopping_patience", 2))
    stale_epochs = 0
    optimizer.zero_grad(set_to_none=True)
    for epoch in range(1, epochs + 1):
        model.train()
        progress = tqdm(train_loader, desc=f"epoch {epoch}/{epochs}")
        for step, batch in enumerate(progress, 1):
            batch = move_batch(batch, device)
            gold_labels = [
                id_to_label[int(label_id)] for label_id in batch["labels"].tolist()
            ]
            target_ids, target_mask, generation_labels = encode_generation_targets(
                model.tokenizer,
                gold_labels,
                batch["reasons"],
                batch["confidences"],
                device,
                max_generation_tokens,
            )
            with torch.autocast(device_type="cuda", dtype=model.compute_dtype):
                logits, generation_loss = model.forward_train(
                    batch, target_ids, target_mask, generation_labels
                )
                class_loss = F.cross_entropy(logits, batch["labels"], weight=weights)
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

        metrics = evaluate_loader(model, validation_loader, device, weights)
        print(f"validation epoch={epoch}: {metrics}")
        save_checkpoint(
            model,
            output_directory / "last",
            config["model"],
            label_to_id,
            feature_stats,
            vocabularies,
            metrics,
        )
        if metrics["macro_f1"] > best_macro_f1:
            best_macro_f1 = metrics["macro_f1"]
            stale_epochs = 0
            save_checkpoint(
                model,
                output_directory / "best",
                config["model"],
                label_to_id,
                feature_stats,
                vocabularies,
                metrics,
            )
        else:
            stale_epochs += 1
            if stale_epochs >= patience:
                print(f"Early stopping after {epoch} epochs")
                break
