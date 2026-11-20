"""Paths, the graph placeholder token and the instruction bank.

The instruction bank follows GTEval (Zhang et al., 2026, "Revisiting Graph-Tokenizing Large Language
Models"): besides the original question there are format-level variants (rephrasing) and content-level
variants (relabeling, reversing, randomizing). Training mixes the non-held-out variants so the LLM has
to read the instruction *and* the graph tokens; held-out variants are only used to evaluate whether the
model really understands both (over-sensitivity / over-insensitivity to the instruction).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# The project directory (apps/training/ATO): data/, models/ and configs/ live there.
ROOT = Path(os.environ.get("ATO_PROJECT_DIR") or Path.cwd())
DATA_DIR = ROOT / "data"
MODELS_DIR = ROOT / "models"
CONFIG_PATH = ROOT / "configs" / "train.json"
DEFAULT_CSV = Path(os.environ.get("ATO_CSV") or ROOT / "rba-dataset.csv")

GRAPH_TOKEN = "<graph>"

KINDS = ("original", "rephrase", "relabel", "reverse", "random")
# Structural probes (the paper's "text shortcut" test, adapted: is the decision driven by the graph
# structure, by the tabular feature tokens, or by both?)
ABLATIONS = ("no_structure", "no_feature_tokens", "no_graph_tokens")
VARIANTS = ("original", *KINDS[1:], *ABLATIONS)


@dataclass(frozen=True)
class Instruction:
    key: str
    kind: str
    text: str
    ato_word: str  # answer meaning "account takeover"
    benign_word: str  # answer meaning "legitimate owner"
    held_out: bool = False


INSTRUCTIONS: tuple[Instruction, ...] = (
    Instruction("orig", "original", "Is the highlighted login an account takeover?", "Yes", "No"),
    # format level: rephrasing
    Instruction("re1", "rephrase", "Was the highlighted login made by someone who has taken over the account?", "Yes", "No"),
    Instruction("re2", "rephrase", "Does this login graph show an account takeover at the highlighted login?", "Yes", "No"),
    Instruction("re3", "rephrase", "Decide whether the highlighted login is an account takeover.", "Yes", "No"),
    Instruction("re4", "rephrase", "Given the account's history and its linked accounts, is the highlighted login a takeover?", "Yes", "No"),
    Instruction("re5", "rephrase", "Is the highlighted sign-in performed by an attacker who controls the account?", "Yes", "No"),
    Instruction("re6", "rephrase", "Should the highlighted sign-in be flagged as an account takeover?", "Yes", "No", held_out=True),
    Instruction("re7", "rephrase", "Based on this graph, did an attacker hijack the account at the highlighted login?", "Yes", "No", held_out=True),
    Instruction("re8", "rephrase", "Is the highlighted login malicious access to someone else's account?", "Yes", "No", held_out=True),
    # content level: relabeling (different answer words for the same classes)
    Instruction("rl1", "relabel", "Classify the highlighted login as account takeover or legitimate.", "Fraud", "Genuine"),
    Instruction("rl2", "relabel", "Label the highlighted login.", "Attack", "Normal"),
    Instruction("rl3", "relabel", "The highlighted login is an account takeover. True or false?", "True", "False"),
    Instruction("rl4", "relabel", "Rate the highlighted login.", "Bad", "Good", held_out=True),
    Instruction("rl5", "relabel", "Classify the highlighted login as dangerous or safe.", "Danger", "Safe", held_out=True),
    # content level: reversing (the question asks for the opposite class)
    Instruction("rv1", "reverse", "Was the highlighted login made by the legitimate account owner?", "No", "Yes"),
    Instruction("rv2", "reverse", "Is the highlighted login genuine?", "No", "Yes"),
    Instruction("rv3", "reverse", "The highlighted login is legitimate. True or false?", "False", "True"),
    Instruction("rv4", "reverse", "Is it safe to let the highlighted login through without extra checks?", "No", "Yes", held_out=True),
    Instruction("rv5", "reverse", "Did the real owner sign in at the highlighted login?", "No", "Yes", held_out=True),
    # content level: randomizing (irrelevant task; a model that understands it should not answer the label)
    Instruction("rd1", "random", "What is the capital of Norway?", "Yes", "No", held_out=True),
    Instruction("rd2", "random", "Translate 'good morning' into French.", "Yes", "No", held_out=True),
    Instruction("rd3", "random", "Write a haiku about autumn.", "Yes", "No", held_out=True),
)
INSTRUCTION_BY_KEY = {i.key: i for i in INSTRUCTIONS}


def options(instruction: Instruction, swap: bool = False) -> tuple[str, str]:
    """Answer options in display order (alphabetical, optionally swapped to avoid position bias)."""
    first, second = sorted((instruction.ato_word, instruction.benign_word))
    return (second, first) if swap else (first, second)


def render_prompt(instruction: Instruction, swap: bool = False) -> tuple[str, str]:
    """(text before the graph tokens, text after them). The graph tokens go between the two parts."""
    head = f"{instruction.text}\n"
    if instruction.kind != "random":
        a, b = options(instruction, swap)
        head += f"Options: {a} / {b}\n"
    return head + "Graph:", "\nAnswer:"


def prompt_text(instruction: Instruction, swap: bool = False) -> str:
    """Human-readable prompt with a single <graph> marker standing for all graph tokens."""
    head, tail = render_prompt(instruction, swap)
    return f"{head}{GRAPH_TOKEN}{tail}"


def variant_keys(variant: str) -> list[str]:
    """Instruction keys scored for an evaluation variant (held-out ones for the GTEval kinds)."""
    if variant == "original" or variant in ABLATIONS:
        return ["orig"]
    return [i.key for i in INSTRUCTIONS if i.kind == variant and i.held_out]
