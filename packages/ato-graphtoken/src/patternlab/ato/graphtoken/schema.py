"""Typed run configuration (``configs/train.json``) with strict loading, dotted overrides and validation."""

from __future__ import annotations

import json
import typing
from dataclasses import MISSING, asdict, dataclass, field, fields, is_dataclass
from pathlib import Path

from .constants import ABLATIONS, CONFIG_PATH, INSTRUCTIONS, KINDS, ROOT, VARIANTS


@dataclass
class DataConfig:
    context_dir: str = "data/context"
    use_attack_ip: bool = True
    mask_target_success: bool = True


@dataclass
class LoraSpec:
    r: int = 16
    alpha: int = 32
    dropout: float = 0.05
    target_modules: list[str] = field(
        default_factory=lambda: ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]
    )


@dataclass
class LLMConfig:
    name: str = "Qwen/Qwen2.5-1.5B-Instruct"
    dtype: str = "bfloat16"
    gradient_checkpointing: bool = False
    lora: LoraSpec = field(default_factory=LoraSpec)


@dataclass
class TokenizerConfig:
    """Graph tokenizer: hetero GNN encoder + feature tokens + projector into the LLM embedding space."""

    hidden: int = 256
    gnn_layers: int = 2
    dropout: float = 0.1
    queries: int = 4  # Q-Former style query tokens over all nodes (0 = none)
    heads: int = 4


@dataclass
class PromptConfig:
    # relative weight of each instruction kind during training (held-out instructions are never used)
    mix: dict[str, float] = field(
        default_factory=lambda: {"original": 2.0, "rephrase": 1.0, "relabel": 1.0, "reverse": 1.0}
    )
    shuffle_options: bool = True


@dataclass
class TrainingConfig:
    folds: list[int] = field(default_factory=list)  # empty = all folds of the context
    epochs: int = 2
    epoch_size: int = 30_000
    batch_size: int = 32
    grad_accum: int = 1
    lr_graph: float = 3e-4
    lr_llm: float = 1e-4
    weight_decay: float = 0.01
    warmup: float = 0.05
    align_steps: int = 300  # first steps train only the graph tokenizer (LLM/LoRA frozen)
    pos_fraction: float = 0.1
    hard_weight: float = 3.0
    drop_sessions: float = 0.15
    tab_noise: float = 0.05
    max_grad_norm: float = 1.0
    monitor_negatives: int = 5_000
    select: str = "last"  # checkpoint used by evaluate / predict: "last" or "best"
    num_workers: int = 8
    seed: int = 42
    device: str = "auto"


@dataclass
class EvaluationConfig:
    batch_size: int = 256
    # benign logins scored per fold (all ATO logins are always scored); 0 = all of them.
    # Subsampled benign logins are re-weighted: ROC-AUC, recall@FPR and FPR stay unbiased, but PR-AUC and
    # precision come out optimistic (about +0.03 at 15% of the benign logins, +0.01 at 50%), so the
    # out-of-fold test set is scored completely by default (exact and comparable with gnn_ensemble).
    val_negatives: int = 20_000
    test_negatives: int = 0
    gteval_negatives: int = 10_000
    variants: list[str] = field(default_factory=lambda: list(VARIANTS[1:]))
    fprs: list[float] = field(default_factory=lambda: [1e-3, 1e-4])
    risk_thresholds: list[float] = field(default_factory=lambda: [0.3, 0.5, 0.7])
    bootstrap: int = 2000
    # out-of-fold predictions.parquet files of other models (e.g. ../gnn_ensemble/artifacts/models/xgb/...)
    # soft-voted with the graph-token LLM; they must come from the same sample / folds
    ensemble_with: list[str] = field(default_factory=list)


@dataclass
class OutputConfig:
    models_dir: str = "models"


@dataclass
class Config:
    data: DataConfig = field(default_factory=DataConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    tokenizer: TokenizerConfig = field(default_factory=TokenizerConfig)
    prompt: PromptConfig = field(default_factory=PromptConfig)
    training: TrainingConfig = field(default_factory=TrainingConfig)
    evaluation: EvaluationConfig = field(default_factory=EvaluationConfig)
    output: OutputConfig = field(default_factory=OutputConfig)

    def path(self, value: str) -> Path:
        """Resolve a config path relative to the project root."""
        p = Path(value)
        return p if p.is_absolute() else ROOT / p

    def to_dict(self) -> dict:
        return asdict(self)


def _check_type(name: str, value, hint) -> object:
    origin = typing.get_origin(hint)
    if hint is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if origin is list:
        (item,) = typing.get_args(hint)
        if not isinstance(value, list):
            raise TypeError(f"{name}: expected a list, got {value!r}")
        return [_check_type(f"{name}[]", v, item) for v in value]
    if origin is dict:
        key_t, val_t = typing.get_args(hint)
        if not isinstance(value, dict):
            raise TypeError(f"{name}: expected an object, got {value!r}")
        return {_check_type(f"{name} key", k, key_t): _check_type(f"{name}.{k}", v, val_t) for k, v in value.items()}
    if (isinstance(hint, type) and not isinstance(value, hint)) or (hint is int and isinstance(value, bool)):
        raise TypeError(f"{name}: expected {hint.__name__}, got {value!r}")
    return value


def _build(cls, data: dict, prefix: str = ""):
    if not isinstance(data, dict):
        raise TypeError(f"{prefix or 'config'}: expected an object")
    hints = typing.get_type_hints(cls)
    names = {f.name for f in fields(cls)}
    unknown = set(data) - names
    if unknown:
        raise KeyError(f"unknown config key(s) {sorted(f'{prefix}{k}' for k in unknown)}")
    kwargs = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        hint = hints[f.name]
        name = f"{prefix}{f.name}"
        kwargs[f.name] = (_build(hint, data[f.name], name + ".") if is_dataclass(hint)
                          else _check_type(name, data[f.name], hint))
    missing = [f.name for f in fields(cls) if f.name not in kwargs and f.default is MISSING and f.default_factory is MISSING]
    if missing:
        raise KeyError(f"missing config key(s) {missing}")
    return cls(**kwargs)


def _apply_override(data: dict, override: str) -> None:
    """``a.b.c=value``; the value is parsed as JSON when possible, otherwise taken as a string."""
    if "=" not in override:
        raise ValueError(f"override {override!r} is not key=value")
    key, raw = override.split("=", 1)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = raw
    node = data
    *parents, leaf = key.strip().split(".")
    for p in parents:
        node = node.setdefault(p, {})
    node[leaf] = value


def validate(cfg: Config) -> Config:
    t, e, p = cfg.training, cfg.evaluation, cfg.prompt
    checks = [
        (t.epochs >= 1, "training.epochs must be >= 1"),
        (t.batch_size >= 1 and t.grad_accum >= 1, "training.batch_size and grad_accum must be >= 1"),
        (0.0 < t.pos_fraction < 1.0, "training.pos_fraction must be in (0, 1)"),
        (0.0 <= t.drop_sessions < 1.0, "training.drop_sessions must be in [0, 1)"),
        (0.0 <= t.warmup < 1.0, "training.warmup must be in [0, 1)"),
        (t.select in ("last", "best"), "training.select must be 'last' or 'best'"),
        (all(k >= 0 for k in t.folds), "training.folds must be non-negative"),
        (cfg.llm.dtype in ("bfloat16", "float16", "float32"), "llm.dtype must be bfloat16, float16 or float32"),
        (cfg.tokenizer.hidden % cfg.tokenizer.heads == 0, "tokenizer.hidden must be divisible by tokenizer.heads"),
        (cfg.tokenizer.queries >= 0 and cfg.tokenizer.gnn_layers >= 1, "tokenizer.queries >= 0, gnn_layers >= 1"),
        (set(p.mix) <= set(KINDS) - {"random"}, f"prompt.mix keys must be in {sorted(set(KINDS) - {'random'})}"),
        (sum(p.mix.values()) > 0 and min(p.mix.values()) >= 0, "prompt.mix weights must be >= 0 with a positive sum"),
        (set(e.variants) <= set(VARIANTS[1:]), f"evaluation.variants must be in {list(VARIANTS[1:])}"),
        (all(0 < f < 1 for f in e.fprs), "evaluation.fprs must be in (0, 1)"),
        (min(e.val_negatives, e.test_negatives, e.gteval_negatives) >= 0, "evaluation *_negatives must be >= 0"),
    ]
    for ok, message in checks:
        if not ok:
            raise ValueError(message)
    for kind, weight in p.mix.items():
        if weight > 0 and not any(i.kind == kind and not i.held_out for i in INSTRUCTIONS):
            raise ValueError(f"prompt.mix uses kind {kind!r} without trainable instructions")
    for variant in e.variants:
        if variant not in ABLATIONS and not any(i.kind == variant and i.held_out for i in INSTRUCTIONS):
            raise ValueError(f"evaluation variant {variant!r} has no held-out instructions")
    return cfg


def config_from_dict(data: dict) -> Config:
    return validate(_build(Config, data))


def load_config(path: Path | str | None = None, overrides: list[str] | None = None) -> Config:
    data = json.loads(Path(path or CONFIG_PATH).read_text())
    for override in overrides or []:
        _apply_override(data, override)
    return config_from_dict(data)
