"""Instruction + graph samples and their batching into LLM inputs.

A sample is (login graph, instruction, option order). The prompt is

    <instruction>\nOptions: A / B\nGraph: <graph> x T\nAnswer:

where the T ``<graph>`` placeholder ids are replaced by the graph tokens inside the model. The answer is
read from the next-token logits of the two answer words (a verbalizer), so one forward pass scores a login.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import torch
from torch_geometric.data import Batch

from patternlab.ato.gnn.graph import GraphStore

from .constants import GRAPH_TOKEN, INSTRUCTION_BY_KEY, INSTRUCTIONS, Instruction, render_prompt


@dataclass(frozen=True)
class EncodedPrompt:
    ids: tuple[int, ...]
    ato_id: int
    benign_id: int


class PromptBank:
    """Tokenised prompts per (instruction, option order), cached."""

    def __init__(self, tokenizer, n_graph_tokens: int):
        if GRAPH_TOKEN not in tokenizer.get_vocab():
            tokenizer.add_special_tokens({"additional_special_tokens": [GRAPH_TOKEN]})
        self.tokenizer = tokenizer
        self.graph_id = tokenizer.convert_tokens_to_ids(GRAPH_TOKEN)
        self.pad_id = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id
        self.n_graph_tokens = n_graph_tokens
        self._cache: dict[tuple, EncodedPrompt] = {}

    def word_id(self, word: str) -> int:
        """First token of the answer word as it follows "Answer:" (with a leading space)."""
        return self.tokenizer.encode(" " + word, add_special_tokens=False)[0]

    def encode(self, instruction: Instruction, swap: bool = False) -> EncodedPrompt:
        key = (instruction, swap)
        if key not in self._cache:
            head, tail = render_prompt(instruction, swap)
            ids = (
                self.tokenizer.encode(head, add_special_tokens=False)
                + [self.graph_id] * self.n_graph_tokens
                + self.tokenizer.encode(tail, add_special_tokens=False)
            )
            ato, benign = self.word_id(instruction.ato_word), self.word_id(instruction.benign_word)
            if ato == benign:
                raise ValueError(f"answer words of {instruction.key!r} share their first token")
            self._cache[key] = EncodedPrompt(tuple(ids), ato, benign)
        return self._cache[key]

    def custom(self, text: str, ato_word: str, benign_word: str, swap: bool = False) -> EncodedPrompt:
        return self.encode(Instruction("custom", "original", text, ato_word, benign_word), swap)


class InstructionGraphDataset(torch.utils.data.Dataset):
    """Training: a random non-held-out instruction per draw (weighted by kind). Evaluation: a fixed
    instruction per target from ``keys`` (round-robin), options in canonical order."""

    def __init__(
        self,
        store: GraphStore,
        target_ids: np.ndarray,
        *,
        keys: list[str] | None = None,
        mix: dict[str, float] | None = None,
        shuffle_options: bool = False,
        drop_sessions: float = 0.0,
        tab_noise: float = 0.0,
    ):
        if (keys is None) == (mix is None):
            raise ValueError("pass either fixed instruction keys (evaluation) or a kind mix (training)")
        self.store = store
        self.target_ids = np.asarray(target_ids, dtype=np.int64)
        self.keys = keys
        self.shuffle_options = shuffle_options
        self.drop_sessions = drop_sessions
        self.tab_noise = tab_noise
        if mix is not None:
            pools = {k: [i.key for i in INSTRUCTIONS if i.kind == k and not i.held_out] for k, w in mix.items() if w > 0}
            self.kinds = list(pools)
            self.pools = pools
            self.kind_weights = torch.tensor([mix[k] for k in self.kinds], dtype=torch.float)

    def __len__(self) -> int:
        return len(self.target_ids)

    def _instruction(self, target: int) -> tuple[str, bool]:
        if self.keys is not None:
            return self.keys[target % len(self.keys)], False
        kind = self.kinds[int(torch.multinomial(self.kind_weights, 1))]
        pool = self.pools[kind]
        swap = self.shuffle_options and bool(torch.rand(()) < 0.5)
        return pool[int(torch.randint(len(pool), ()))], swap

    def __getitem__(self, i: int):
        target = int(self.target_ids[i])
        key, swap = self._instruction(target)
        return self.store.build(target, self.drop_sessions, self.tab_noise), key, swap


class Collator:
    """Left-padded prompt ids (so the answer position is the last one) + the batched graphs."""

    def __init__(self, bank: PromptBank):
        self.bank = bank

    def __call__(self, samples) -> dict:
        graphs, keys, swaps = zip(*samples)
        prompts = [self.bank.encode(INSTRUCTION_BY_KEY[k], s) for k, s in zip(keys, swaps)]
        return self.batch(list(graphs), prompts, list(keys))

    def batch(self, graphs: list, prompts: list[EncodedPrompt], keys: list[str]) -> dict:
        length = max(len(p.ids) for p in prompts)
        input_ids = torch.full((len(prompts), length), self.bank.pad_id, dtype=torch.long)
        attention_mask = torch.zeros((len(prompts), length), dtype=torch.long)
        for row, p in enumerate(prompts):
            input_ids[row, length - len(p.ids):] = torch.tensor(p.ids)
            attention_mask[row, length - len(p.ids):] = 1
        return {
            "graph": Batch.from_data_list(graphs),
            "input_ids": input_ids,
            "attention_mask": attention_mask,
            "position_ids": (attention_mask.cumsum(-1) - 1).clamp(min=0),
            "ato_ids": torch.tensor([p.ato_id for p in prompts]),
            "benign_ids": torch.tensor([p.benign_id for p in prompts]),
            "keys": keys,
        }
