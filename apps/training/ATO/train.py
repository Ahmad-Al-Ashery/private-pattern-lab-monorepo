"""Train one graph-token LLM per cross-validation fold.

    python train.py                                   # all folds, configs/train.json
    python train.py --folds 0 --set training.epochs=1 # one fold, override any config value
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from patternlab.ato.gnn.utils import resolve_device, setup_logging  # noqa: E402
from patternlab.ato.graphtoken.constants import CONFIG_PATH  # noqa: E402
from patternlab.ato.graphtoken.graph import open_store  # noqa: E402
from patternlab.ato.graphtoken.schema import load_config  # noqa: E402
from patternlab.ato.graphtoken.training import train_fold  # noqa: E402


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=CONFIG_PATH)
    p.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE",
                   help="override a config value, e.g. training.epochs=1 (repeatable)")
    p.add_argument("--folds", type=int, nargs="+", help="shortcut for --set training.folds=[...]")
    args = p.parse_args(argv)
    setup_logging()

    overrides = args.overrides + ([f"training.folds={json.dumps(args.folds)}"] if args.folds else [])
    cfg = load_config(args.config, overrides)
    device = resolve_device(cfg.training.device)
    store = open_store(cfg)
    for fold in cfg.training.folds or list(range(store.n_folds)):
        train_fold(cfg, store, fold, device)


if __name__ == "__main__":
    main()
