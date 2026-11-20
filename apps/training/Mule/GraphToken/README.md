# Account mule GraphToken

Trains a Qwen 1.5B LoRA model on account profiles produced by `../ETL`. Each JSONL line is one account. The class head learns `verdict.call` (`mule` or `not_mule`). The language model is teacher-forced to write `{"call","marks","score"}`, where `marks` is a list of short tokens.

Window MLPs read `signals.activity` for `day`, `week`, `month`, and `quarter`, plus one token for endpoints and graph stats. A GINE encoder reads `signals.neighborhood` as a two-hop graph: the account, its devices and IPs, and the linked accounts joined to the endpoints they share. A linked account on two endpoints closes a cycle through the account, which is how shared-device rings show up. Checkpoints trained before this graph (4 node and 8 edge channels) do not load.

```bash
python tools/split_jsonl.py --input ../ETL/data/accounts.jsonl --output-directory data
python tools/validate_jsonl.py data/train.jsonl data/validation.jsonl data/test.jsonl
python train.py --config configs/train.json
```

Training needs a CUDA GPU. Evaluation scores the class head only.
