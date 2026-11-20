# graphToken: graph-tokenizing LLM for account-takeover detection

The same login graphs and per-login features as `../gnn_ensemble` are turned into **graph tokens** and
given to an LLM (Qwen2.5-1.5B-Instruct + LoRA) as part of an instruction prompt. The design follows the
GTokenLLM framework and the GTEval protocol of *Revisiting Graph-Tokenizing Large Language Models*
(Zhang et al., 2026, [arXiv:2605.03514](https://arxiv.org/abs/2605.03514)).

```
python run.py sync training/ATO     # from the repo root; packages pinned in pyproject.toml
./run.sh                    # preprocessing -> train (5 folds) -> evaluate; TRAIN_FOLDS=0 ./run.sh for one fold
python -m pytest tests      # unit tests
```

## Layout

| path | content |
|---|---|
| `patternlab.ato.gnn` | preprocessing package (`packages/ato-gnn`, pinned in `pyproject.toml`); it writes to `data/` |
| `patternlab.ato.graphtoken` | the graph-token LLM (`packages/ato-graphtoken`): `constants` (instruction bank), `schema` (typed config), `features` (feature-token groups), `graph` (graph access, subsampling), `dataset` (prompts + batching), `model/encoders` (graph tokenizer), `model/classifier` (LLM + LoRA + verbalizer), `training`, `checkpoint`, `output` (metrics) |
| `train.py`, `evaluate.py`, `predict.py` | entry points |
| `configs/train.json` | every setting; override any value with `--set section.key=value` |
| `data/` | preprocessing outputs (`store`, `sample`, `reorder`, `context`, `inspect`) and exported `jsonl/` |
| `models/fold<k>/{last,best}/` | `adapter/` (LoRA), `tokenizer/` (with `<graph>`), `structured_modules.safetensors` (graph tokenizer), `metadata.json` |
| `models/` | `scores.parquet`, `predictions.parquet`, `metrics.json` after `evaluate.py` |
| `tools/` | `split_jsonl` exports the instruction dataset as JSONL; `validate_jsonl` checks it |
| `tests/` | config / instruction bank, CV splits, metrics |

## From login graph to answer

```
login graph (atognn) ──► HeteroGraphEncoder (GNN) ──► GraphTokenizer ──► 23 graph tokens ──┐
per-login features   ──► FeatureTokenizer (6 groups) ─┘    (projected to the LLM's        │
                                                            embedding scale)              ▼
"Is the highlighted login an account takeover?\nOptions: No / Yes\nGraph: <graph>×23\nAnswer:"  ──► Qwen2.5 + LoRA
                                                                     score = logit(" Yes") − logit(" No")
```

The 23 graph-token slots, in fixed order:
* **2 anchors:** the analysed login and its account.
* **11 type pools:** an attention pool for each node type (session, account, IP, ASN, country, …).
* **4 Q-Former queries** over all nodes.
* **6 feature tokens:** account, previous login, login, graph, network Freeman, client Freeman.

The prompt carries **no features as text**, so the LLM can only decide through the graph tokens. That
avoids the "text shortcut" the paper found in several GTokenLLMs.

## Training (per CV fold, same folds as gnn_ensemble)
1. **Alignment:** the first `align_steps` steps train only the graph tokenizer while the LLM stays frozen,
   so the graph tokens learn to land in the LLM's embedding space.
2. **Joint tuning:** the graph tokenizer and LoRA are trained together.
   * Each epoch draws `epoch_size` graphs: 10% ATO, with hard benign logins over-sampled.
   * Each graph is paired with a random **training** instruction (original, rephrased, relabelled or reversed),
     with the answer options shuffled. This follows the paper's finding that instruction diversity improves
     understanding of graph tokens.
3. Held-out instructions are never trained on.

## Evaluation (`evaluate.py`)
* **Out-of-fold metrics** (original instruction):
  * Each fold's checkpoint scores its own test fold. The score is calibrated, and thresholds are picked,
    on that fold's validation part.
  * Reported: ROC-AUC, PR-AUC with 95% CI, EER, recall at 0.1% / 0.01% FPR, precision / F1 / MCC,
    the paper's risk bands, and recall per scenario.
  * By default every test login is scored, so the numbers are directly comparable with `gnn_ensemble`.
    `evaluation.test_negatives` subsamples benign logins with weights. That is faster, but PR-AUC then
    comes out slightly high (about +0.03 at 15%).
* **GTEval** (held-out instructions, on a test subsample):

  | variant | what it tests | what a model that understands the tokens shows |
  |---|---|---|
  | `rephrase` | unseen wording | same AUC, high agreement with the original |
  | `relabel` | unseen answer words (Bad/Good, Danger/Safe) | same AUC |
  | `reverse` | the question asks for the opposite class | AUC stays high. **AUC < 0.5 means the model ignores the instruction** (over-insensitive). |
  | `random` | an irrelevant question | answer-word mass near 0 |
  | `no_structure` | graph reduced to the login itself | how much the neighbourhood (history, linked accounts) matters |
  | `no_feature_tokens` / `no_graph_tokens` | one token group zeroed | which source the LLM relies on |
* **Ensemble:** add the gnn_ensemble predictions to `evaluation.ensemble_with`, for example
  `"../gnn_ensemble/artifacts/models/xgb/predictions.parquet"`, to soft-vote them with the LLM.
  This only works if both pipelines used the same sample and folds (same preprocessing arguments and
  seed); the code checks the fold assignment and refuses otherwise.

## Cost (RTX A5500 16 GB, Qwen2.5-1.5B, bf16)
Measured: training runs at roughly 50 graphs/s and inference at roughly 215–300 graphs/s.

| stage | rough time |
|---|---|
| one fold with defaults (2 epochs × 30k graphs) | ~20–25 min |
| full out-of-fold scoring of ~2M test logins | ~2 h |
| validation subsample plus GTEval | ~20 min |

`TRAIN_FOLDS=0` runs a single fold. `evaluate.py --reuse-scores` recomputes the metrics without the LLM.
`llm.name` can point to any causal LM with a Hugging Face tokenizer.

## Ask a checkpoint directly
```
python predict.py --pick positive                     # random held-out ATO login, original question
python predict.py --row-id 1234567 --instruction rv4  # held-out reversed question
python predict.py --pick negative --text "Is this sign-in suspicious?" --ato-word Yes --benign-word No
python predict.py --pick positive --generate 8        # free-text answer generated from the graph tokens
```
