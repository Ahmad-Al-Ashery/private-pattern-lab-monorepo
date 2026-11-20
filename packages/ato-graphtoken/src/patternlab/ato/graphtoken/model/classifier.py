"""Graph-tokenizing LLM: the graph tokens replace the ``<graph>`` placeholders of the prompt, the LLM (LoRA)
reads instruction + graph, and the answer is scored with the two answer words of the instruction.

score = logit(ato word) - logit(benign word) at the answer position; sigmoid(score) is the ATO probability
under the two-word verbalizer. ``label_mass`` = probability of either answer word over the whole vocabulary
(how much the LLM is "answering the task" at all, used by the randomizing probe).
"""

from __future__ import annotations

import torch
from peft import LoraConfig, get_peft_model
from torch import nn
from transformers import AutoModelForCausalLM

from ..schema import Config
from .encoders import FeatureTokenizer, GraphTokenizer, HeteroGraphEncoder

DTYPES = {"bfloat16": torch.bfloat16, "float16": torch.float16, "float32": torch.float32}


def load_llm(cfg: Config, tokenizer):
    llm = AutoModelForCausalLM.from_pretrained(cfg.llm.name, dtype=DTYPES[cfg.llm.dtype])
    if len(tokenizer) > llm.get_input_embeddings().weight.shape[0]:  # the placeholder token needs a row
        llm.resize_token_embeddings(len(tokenizer))
    llm.config.use_cache = False
    return llm


def add_lora(llm, cfg: Config):
    spec = cfg.llm.lora
    lora = LoraConfig(
        task_type="CAUSAL_LM",
        r=spec.r,
        lora_alpha=spec.alpha,
        lora_dropout=spec.dropout,
        target_modules=spec.target_modules,
    )
    model = get_peft_model(llm, lora)
    if cfg.llm.gradient_checkpointing:
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    return model


class GraphTokenLLM(nn.Module):
    def __init__(self, llm, encoder: HeteroGraphEncoder, features: FeatureTokenizer, tokenizer: GraphTokenizer,
                 graph_token_id: int):
        super().__init__()
        self.llm = llm
        self.structured = nn.ModuleDict({"encoder": encoder, "features": features, "tokenizer": tokenizer})
        self.graph_token_id = graph_token_id

    @property
    def n_graph_tokens(self) -> int:
        return self.structured["tokenizer"].n_tokens

    def graph_tokens(self, graph, drop: frozenset[str] = frozenset()) -> torch.Tensor:
        h = self.structured["encoder"](graph)
        feats = self.structured["features"](graph.tab)
        return self.structured["tokenizer"](h, graph, feats, drop)

    def set_llm_trainable(self, trainable: bool) -> None:
        for name, p in self.llm.named_parameters():
            if "lora_" in name:
                p.requires_grad_(trainable)

    def embed_prompt(self, graph, input_ids, drop: frozenset[str] = frozenset()) -> torch.Tensor:
        """Token embeddings of the prompt with the ``<graph>`` placeholders replaced by graph tokens."""
        embeds = self.llm.get_input_embeddings()(input_ids)
        tokens = self.graph_tokens(graph, drop).to(embeds.dtype)
        slots = (input_ids == self.graph_token_id).unsqueeze(-1)
        if int(slots.sum()) != tokens.shape[0] * tokens.shape[1]:
            raise ValueError("prompt placeholders and graph tokens disagree")
        return embeds.masked_scatter(slots, tokens)

    def forward(self, graph, input_ids, attention_mask, position_ids, ato_ids, benign_ids,
                drop: frozenset[str] = frozenset()) -> tuple[torch.Tensor, torch.Tensor]:
        embeds = self.embed_prompt(graph, input_ids, drop)
        out = self.llm(
            inputs_embeds=embeds, attention_mask=attention_mask, position_ids=position_ids, logits_to_keep=1
        )
        logits = out.logits[:, -1].float()
        ato = logits.gather(1, ato_ids[:, None]).squeeze(1)
        benign = logits.gather(1, benign_ids[:, None]).squeeze(1)
        log_norm = torch.logsumexp(logits, dim=-1)
        label_mass = torch.exp(ato - log_norm) + torch.exp(benign - log_norm)
        return ato - benign, label_mass


def build_model(cfg: Config, llm, graph_token_id: int, *, node_dims: dict, vocab_sizes: dict, edge_types: list,
                feature_groups: list[list[int]]) -> GraphTokenLLM:
    """Assemble the GTokenLLM around an (already LoRA-wrapped) LLM."""
    t = cfg.tokenizer
    embedding = llm.get_input_embeddings().weight
    embed_rms = float(embedding.detach().float().pow(2).mean().sqrt())
    encoder = HeteroGraphEncoder(node_dims, vocab_sizes, edge_types, t.hidden, t.gnn_layers, t.dropout)
    features = FeatureTokenizer(feature_groups, t.hidden, t.dropout)
    tokenizer = GraphTokenizer(list(node_dims), len(feature_groups), t.hidden, t.queries, t.heads,
                               embedding.shape[1], embed_rms, t.dropout)
    return GraphTokenLLM(llm, encoder, features, tokenizer, graph_token_id)
