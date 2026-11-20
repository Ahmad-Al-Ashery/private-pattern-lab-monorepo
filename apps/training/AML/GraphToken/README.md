# GraphToken AML classifier

This is a graph-token AML model for the supplied JSONL format. It predicts
`label`, a list of reason tags, and `confidence`; `updates` is optional.
It uses all transaction snapshot values, a real bidirectional PyTorch Geometric
graph, trigger metadata, and a LoRA-adapted 1.5B Hugging Face model.

## What enters the model

- **4 feature tokens:** current/24h, 7d, 30d, and 90d snapshot features.
- **8 graph tokens:** target-conditioned compression of a four-layer GINE graph.
- **1 trigger token:** independent type and category embeddings.
- **1 decision token:** its final LLM state feeds a fixed class head.

Nodes only contain `[is_customer, is_merchant, is_target_sender,
is_target_receiver]`. Sender and receiver are independent flags. Every logical
relationship becomes two message-passing edges. The eight edge values are logged
time difference, direct amount, opposite amount, both target-amount ratios,
direction sign, depth, and target-edge flag. Directional amounts are not summed.

The loss is weighted cross-entropy on `output.label`, plus teacher-forced
generation of JSON with `label`, a list of reason tags, and `confidence`.
`updates` is optional: it is reconstructed from earlier same-entity AML triggers
and omitted when empty.

## Layout

```text
data/                 JSONL input and schema notes
configs/train.json    model and training settings
patternlab/aml/graphtoken/schema.py  parse, target resolution, mirror deduplication
patternlab/aml/graphtoken/output.py  JSON decision format and optional updates
patternlab/aml/graphtoken/features.py feature transforms and train-only statistics
patternlab/aml/graphtoken/graph.py   logical relationships -> bidirectional PyG graph
patternlab/aml/graphtoken/dataset.py dataset and batching
patternlab/aml/graphtoken/model/     structured token encoders and LoRA classifier
patternlab/aml/graphtoken/training.py training and metrics
models/               saved best/last checkpoints
tools/                validation and entity-grouped splitting
train.py              training entry point
evaluate.py           held-out evaluation entry point
predict.py            JSONL predictions: label, reason tags, confidence, optional updates
```

## Install

Use Python 3.10 or newer in a virtual environment. Install a CUDA-enabled PyTorch
build appropriate for the machine, then install the remaining requirements:

```bash
python run.py sync training/AML      # from the repo root; packages pinned in ../pyproject.toml
```

The default is `Qwen/Qwen2.5-1.5B` with NF4 4-bit loading and rank-16 LoRA. CUDA
is mandatory: the code exits instead of silently using CPU.

## Prepare data

Copy your splits into `data/train.jsonl`, `data/validation.jsonl`, and
`data/test.jsonl`. To split `data/amlnet_thawani_list_reasons.jsonl` by `entity_id`:

```bash
python tools/split_jsonl.py --input data/amlnet_thawani_list_reasons.jsonl --output-directory data
```

To validate the example without PyTorch:

```bash
PYTHONPATH=. python tools/validate_jsonl.py data/example.jsonl
PYTHONPATH=. python -m unittest tests.test_schema tests.test_output
```

If you have one raw file, split it by `entity_id` (and stratify by rarest label)
to prevent one entity appearing in multiple splits:

```bash
python tools/split_jsonl.py --input data/raw.jsonl --output-directory data
```

For time-ordered production data, upstream chronological splits are preferable.

## Train and evaluate

Run from this project directory:

```bash
python train.py --config configs/train.json
python evaluate.py --checkpoint models/best --data data/test.jsonl
python predict.py --checkpoint models/best --input data/new.jsonl
```

Validation, `evaluate.py`, and checkpoint selection use the class head on
`output.label` only (accuracy, balanced accuracy, macro-F1). Reason and
confidence are not scored. `models/best/metadata.json` records the label mapping,
generated targets, feature statistics, configuration, and best validation
metrics. `predict.py` writes one JSON object per line with `label`, a `reason`
tag list, `confidence`, and `updates` only when there are earlier same-entity
AML predictions.
