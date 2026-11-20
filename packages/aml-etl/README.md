# ETL

Turn the Thawani / AMLNet CSV into Algorithm 2 detection features (amount,
temporal, network, layering/integration) and optional `eval_zeroshot` JSONL.
Money is Omani rial (OMR). Paper AUD bands are converted at `AUD_TO_OMR` and
rounded (A$10,000 → OMR 2,750).

```bash
uv sync            # in the app that pins patternlab-aml-etl (e.g. apps/training/AML)
```

Run it from `apps/training/AML` (the defaults are relative to the working directory):

```bash
python run.py training/AML python -m patternlab.aml.etl    # from the repo root
```

That reads `AMLNet_August 2025.csv` and writes `ETL/amlnet_features.csv` (override with `--input` / `--output`).

JSONL gold `output.reason` is a list of reason-code tags from
`prompts/reason_codes.json`, filled by `programmatic_reason.py` (no API
cost). Undersampled-out benign rows never get a reason. Older JSONL files
that store a prose reason are left as they are. The LLM path in
`reason_builder.py` must return ids from that same list: `--jsonl-reason-provider openai`
(`gpt-5.6-luna`, `OPENAI_API_KEY`), `gemini` (`gemini-3.6-flash`,
`GEMINI_API_KEY`), or `ollama` (`qwen3:14b` at `http://10.10.10.2:11434`).
Keys go in `env/training.env` at the repo root. Override the model with `--jsonl-reason-model`.

The JSONL `input.tx` keeps the JSON forest; the reason LLM sees `forest_to_text`
instead.

## Commands

From `2-AMLNet/`:

```bash
python -m patternlab.aml.etl --input "AMLNet_August 2025.csv" --output ETL/amlnet_features.csv
python -m patternlab.aml.etl --output ETL/amlnet_features.parquet
python -m patternlab.aml.etl --nrows 10000
```

Also write JSONL (gold labels stay in `output`, not `input`).

Omit `--jsonl-undersample-benign` to write every row. With the flag, every AML
row is kept (`layering` / `structuring` / `integration`) and benign rows are
random-undersampled to N (`benign_normal` and `benign_high_velocity`, in
proportion). `0` keeps AML only.

```bash
python -m patternlab.aml.etl --jsonl ETL/amlnet_eval.jsonl --jsonl-undersample-benign 200
python -m patternlab.aml.etl --from-features ETL/amlnet_features_thawanti.parquet --jsonl ETL/amlnet_thawanti.jsonl --jsonl-undersample-benign 12000
python -m patternlab.aml.etl --from-features ETL/amlnet_features.parquet --jsonl ETL/amlnet_train.jsonl --jsonl-undersample-benign 12000 --jsonl-reason-provider gemini
python -m patternlab.aml.etl --from-features ETL/amlnet_features_thawanti.parquet --jsonl ETL/amlnet_thawanti.jsonl --jsonl-undersample-benign 12000 --jsonl-reason-provider ollama
python -m patternlab.aml.etl --jsonl ETL/amlnet_aml_only.jsonl --jsonl-undersample-benign 0
```

A/B in-out network chain (default depth 7, 5 unique children per in/out direction):

```bash
python -m patternlab.aml.etl --network-depth 7 --network-children 5
```

## Outputs

| File | What |
|---|---|
| `.csv` / `.parquet` | One row per transaction + Algorithm 2 features |
| `.jsonl` | One eval record per tx; `input.tx` has Algorithm 2 floats plus `inflow_chain` (JSON z2 forest); labels stay in `output` |
