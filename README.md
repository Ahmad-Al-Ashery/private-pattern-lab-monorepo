# Pattern-lab monorepo

One repository and one `.gitignore`. Each piece of shared code lives in exactly one folder under `packages/`. Each app under `apps/` is its own uv project with its own `uv.lock` and `.venv`, and it pins package releases. A release is a git tag `<package>-vX.Y.Z` on the remote (`git@github.com-raptorx:Ahmad-Al-Ashery/pattern-lab-monorepo.git`). Old versions are tags, not folders.

```
packages/                      import name                    used by
  aml-etl          patternlab.aml.etl          training/AML (1.0.0), inference (1.1.0)
  aml-graphtoken   patternlab.aml.graphtoken   training/AML, inference
  mule-etl         patternlab.mule.etl         training/Mule, inference
  mule-graphtoken  patternlab.mule.graphtoken  training/Mule, inference
  ato-gnn          patternlab.ato.gnn          training/ATO, inference
  ato-graphtoken   patternlab.ato.graphtoken   training/ATO, inference   (needs ato-gnn >=1,<2)
  sequence         patternlab.sequence         inference
apps/
  BuildingDataSet  AMLNet + PhantomLedger (C++) -> OUTPUT/*.parquet
  training/AML     ETL -> GraphToken (intent)        own env + lock
  training/Mule    ETL -> GraphToken (mule)          own env + lock
  training/ATO     ato-gnn stages -> GraphToken (ATO) own env + lock
  inference        cron: ATO, intent, mule, sequence, motif (CPU torch)
  benchmark        baselines on the BuildingDataSet parquets
  discovery        customer laundering-pattern discovery (VPN -> ClickHouse -> K8s Job -> report.md); live packages/ source
env/               <app>.env.example (tracked); <app>.env (yours, git-ignored)
pyproject.toml     "dev" workspace: live, editable source of packages/*, no pins
run.py             run / sync / test any project in its own environment
scripts/release.py bump a package version, commit, tag
```

The two `aml-etl` versions are both in use. 1.1.0 adds the ClickHouse loader and `history_key` (per-customer history) that the intent cron needs. Training still builds its JSONL with 1.0.0. On the same rows both versions write the same features, but the JSONL differs.

## Setup

```bash
uv --version                 # uv >= 0.5; Python 3.12 is picked from .python-version
cp env/training.env.example env/training.env        # and inference / BuildingDataSet / benchmark
python run.py sync           # every project; or: python run.py sync training/Mule
python run.py versions       # which patternlab-* release each project runs
python run.py test           # each project's tests in its own environment
```

The app pins fetch from GitHub over SSH through the `github.com-raptorx` host alias in `~/.ssh/config`. Any machine that runs `uv sync` for an app needs that alias, or a `git config url.<...>.insteadOf` that maps it.

## Run

```bash
python run.py training/Mule ./run.sh                                   # ETL -> GraphToken
python run.py training/AML python -m patternlab.aml.etl --nrows 20000 --jsonl ETL/data/sample.jsonl
python run.py training/AML ./GraphToken/run.sh
python run.py training/ATO ./run.sh                                    # CSV from BuildingDataSet/OUTPUT
python run.py inference ./cron/run.sh
python run.py benchmark ./run_all.sh
apps/discovery/run.sh --dry-run                                       # then apps/discovery/run.sh; see apps/discovery/README.md
python run.py BuildingDataSet python merge_pipeline/...                # see apps/BuildingDataSet/README.md
```

`run.py <project> ...` runs from the project folder in that project's `.venv`, after exporting `env/<app>.env`. The `run.sh` scripts also read `env/<app>.env` when you start them some other way, as long as their environment is active.

Inference image (CPU), built with SSH forwarding so uv can fetch the pinned packages:

```bash
docker build --ssh default -t aml-inference:latest apps/inference
```

## Change code, release, move an app

1. Edit `packages/<pkg>/...`. The dev workspace (`uv sync` at the root, then `uv run pytest`) always uses the live source.
2. Release: `python scripts/release.py <pkg> X.Y.Z --push`. This sets `version` in `packages/<pkg>/pyproject.toml`, commits, tags `<pkg>-vX.Y.Z` and pushes both. The version lives only in `pyproject.toml`.
3. Move an app: change the `tag` of that package in `apps/<app>/pyproject.toml`, then run `python run.py sync <app>`. No other app changes.

A package declares version ranges for other packages (`patternlab-ato-gnn>=1.0,<2`). Only apps pin exact tags, and only apps have git sources. An incompatible pin fails at `uv lock`, not at run time.

Code moves into `packages/` when more than one app (or training domain) uses it. Code that only one app uses stays in that app: cron, motif, taxonomy, contract, the ATO ClickHouse adapter, benchmark `common/`, and PhantomLedger. `sequence` is a package on purpose, so the model can be versioned on its own.

## Data and models

Nothing large is in git. Data stays where each app writes it (`ETL/data`, `GraphToken/data`, `OUTPUT/`, `cache/`, and so on). Model weights stay in each app's `models/` folders and on the Hugging Face Hub (`AhmadAlAshery/graphToken`). The one small exception is `apps/inference/sequence/sepagen_model.pt`. The inference scripts clone llama.cpp into `apps/inference/llama.cpp` (ignored) when it is missing.
