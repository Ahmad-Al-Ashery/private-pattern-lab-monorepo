"""Ask a trained fold checkpoint about single logins, with any instruction.

    python predict.py --pick positive                         # a random ATO login of fold 0's test part
    python predict.py --row-id 1234567 --instruction rv4      # a specific login, a held-out reversed question
    python predict.py --pick negative --text "Is this login suspicious?" --ato-word Yes --benign-word No
    python predict.py --pick positive --generate 8            # also let the LLM write its answer freely

The printed probability is the raw two-word verbalizer probability (not calibrated per fold).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import numpy as np  # noqa: E402
import polars as pl  # noqa: E402
import torch  # noqa: E402

from patternlab.ato.gnn.utils import resolve_device, setup_logging  # noqa: E402
from patternlab.ato.graphtoken.checkpoint import fold_dir, load_checkpoint  # noqa: E402
from patternlab.ato.graphtoken.constants import CONFIG_PATH, INSTRUCTION_BY_KEY, prompt_text  # noqa: E402
from patternlab.ato.graphtoken.dataset import Collator  # noqa: E402
from patternlab.ato.graphtoken.graph import describe, open_store  # noqa: E402
from patternlab.ato.graphtoken.schema import load_config  # noqa: E402
from patternlab.ato.graphtoken.training import autocast_dtype, forward, to_device  # noqa: E402


def pick_target(store, args) -> int:
    t = store.targets
    if args.target is not None:
        return args.target
    if args.row_id is not None:
        hit = t.filter(pl.col("row_id") == args.row_id)
        if hit.is_empty():
            raise SystemExit(f"row_id {args.row_id} is not an analysed login of this context")
        return int(hit["target"][0])
    t = t.filter(pl.col("fold") == args.fold)
    if args.pick != "random":
        t = t.filter(pl.col("label") == int(args.pick == "positive"))
    return int(t["target"][int(np.random.default_rng(args.seed).integers(t.height))])


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=CONFIG_PATH)
    p.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--fold", type=int, default=0, help="checkpoint fold (pick a login from its test part)")
    p.add_argument("--checkpoint", type=Path, help="checkpoint directory (default models/fold<k>/<training.select>)")
    p.add_argument("--target", type=int, help="target index in data/context/targets.parquet")
    p.add_argument("--row-id", type=int, help="original CSV index of an analysed login")
    p.add_argument("--pick", choices=("positive", "negative", "random"), default="positive")
    p.add_argument("--instruction", default="orig", choices=sorted(INSTRUCTION_BY_KEY), help="instruction bank key")
    p.add_argument("--text", help="custom instruction instead of --instruction")
    p.add_argument("--ato-word", default="Yes")
    p.add_argument("--benign-word", default="No")
    p.add_argument("--drop", nargs="*", choices=("structure", "features"), default=[], help="zero graph token groups")
    p.add_argument("--generate", type=int, default=0, help="also generate this many tokens freely")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args(argv)
    setup_logging()

    cfg = load_config(args.config, args.overrides)
    device = resolve_device(cfg.training.device)
    store = open_store(cfg)
    model, bank, metadata = load_checkpoint(args.checkpoint or fold_dir(cfg, args.fold) / cfg.training.select, device)
    target = pick_target(store, args)
    row = store.targets.filter(pl.col("target") == target).row(0, named=True)
    if row["fold"] == metadata["fold"]:
        note = "held-out (test fold of this checkpoint)"
    elif row["inner_val"]:
        note = "validation part of this checkpoint"
    else:
        note = "SEEN IN TRAINING by this checkpoint"

    if args.text:
        prompt = bank.custom(args.text, args.ato_word, args.benign_word)
        shown = f"{args.text}\nOptions: {args.ato_word} / {args.benign_word}\nGraph: <graph>\nAnswer:"
        words = (args.ato_word, args.benign_word)
    else:
        instruction = INSTRUCTION_BY_KEY[args.instruction]
        prompt, shown = bank.encode(instruction), prompt_text(instruction)
        words = (instruction.ato_word, instruction.benign_word)
    graph = store.build(target)
    batch = to_device(Collator(bank).batch([graph], [prompt], ["custom"]), device)
    drop = frozenset(args.drop)
    with torch.no_grad():
        score, mass = forward(model, batch, autocast_dtype(cfg), drop)
    prob = float(torch.sigmoid(score.float())[0])

    print(json.dumps({k: row[k] for k in ("target", "row_id", "label", "scenario", "fold")}, default=str), f"-> {note}")
    print("graph:", json.dumps(describe(graph)))
    print(f"--- prompt ({model.n_graph_tokens} graph tokens at <graph>) ---\n{shown}\n---")
    print(f"P(account takeover) = {prob:.4f}   answer: {words[0] if prob >= 0.5 else words[1]}"
          f"   answer-word mass: {float(mass[0]):.3f}")

    if args.generate:
        with torch.no_grad(), torch.autocast(device.type, dtype=autocast_dtype(cfg) or torch.float32,
                                             enabled=autocast_dtype(cfg) is not None):
            embeds = model.embed_prompt(batch["graph"], batch["input_ids"], drop)
            generated = model.llm.generate(inputs_embeds=embeds, attention_mask=batch["attention_mask"],
                                           max_new_tokens=args.generate, do_sample=False, repetition_penalty=1.0, use_cache=True,
                                           pad_token_id=bank.pad_id)
        print("generated:", repr(bank.tokenizer.decode(generated[0], skip_special_tokens=True)))


if __name__ == "__main__":
    main()
