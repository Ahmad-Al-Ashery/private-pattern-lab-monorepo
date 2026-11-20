#!/usr/bin/env python3
"""Train the graph-token LoRA model on labels, reasons, and confidence."""

import argparse
import json
from pathlib import Path

from patternlab.aml.graphtoken.training import train_from_config


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="configs/train.json")
    args = parser.parse_args()
    project_root = Path(__file__).resolve().parent
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = project_root / config_path
    config = json.loads(config_path.read_text(encoding="utf-8"))
    train_from_config(config, project_root)


if __name__ == "__main__":
    main()

