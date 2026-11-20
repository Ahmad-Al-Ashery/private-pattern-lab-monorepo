"""Qwen 1.5B + LoRA classifier fed by continuous structured tokens."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import torch
from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training
from torch import nn
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

from ..constants import MAX_GENERATION_TOKENS
from .encoders import (
    BidirectionalGraphEncoder,
    SnapshotFeatureTokenizer,
    TargetConditionedGraphTokenizer,
    TriggerTokenizer,
)


class GraphTokenClassifier(nn.Module):
    def __init__(
        self,
        model_config: dict[str, Any],
        num_classes: int,
        trigger_type_count: int,
        trigger_category_count: int,
        adapter_path: str | Path | None = None,
    ) -> None:
        super().__init__()
        if not torch.cuda.is_available():
            raise RuntimeError(
                "CUDA is required. This project intentionally has no CPU training fallback."
            )

        self.model_config = model_config
        self.load_in_4bit = bool(model_config.get("load_in_4bit", True))
        self.compute_dtype = (
            torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        )
        quantization_config = None
        if self.load_in_4bit:
            quantization_config = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_compute_dtype=self.compute_dtype,
                bnb_4bit_use_double_quant=True,
            )

        base_model_name = model_config["base_model"]
        self.tokenizer = AutoTokenizer.from_pretrained(base_model_name, use_fast=True)
        if self.tokenizer.pad_token_id is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        base = AutoModelForCausalLM.from_pretrained(
            base_model_name,
            dtype=self.compute_dtype,
            quantization_config=quantization_config,
            device_map={"": torch.cuda.current_device()},
        )
        base.config.use_cache = False
        if adapter_path is None:
            if self.load_in_4bit:
                base = prepare_model_for_kbit_training(
                    base,
                    use_gradient_checkpointing=bool(
                        model_config.get("gradient_checkpointing", True)
                    ),
                    gradient_checkpointing_kwargs={"use_reentrant": False},
                )
            elif model_config.get("gradient_checkpointing", True):
                base.gradient_checkpointing_enable(
                    gradient_checkpointing_kwargs={"use_reentrant": False}
                )
            lora_config = LoraConfig(
                task_type="CAUSAL_LM",
                r=int(model_config.get("lora_rank", 16)),
                lora_alpha=int(model_config.get("lora_alpha", 32)),
                lora_dropout=float(model_config.get("lora_dropout", 0.05)),
                target_modules=model_config.get("lora_target_modules"),
                bias="none",
            )
            self.llm = get_peft_model(base, lora_config)
        else:
            self.llm = PeftModel.from_pretrained(
                base, str(adapter_path), is_trainable=False
            )

        llm_size = int(base.config.hidden_size)
        graph_hidden = int(model_config.get("graph_hidden_size", 256))
        dropout = float(model_config.get("dropout", 0.1))
        self.feature_tokenizer = SnapshotFeatureTokenizer(
            int(model_config.get("feature_hidden_size", 256)), llm_size, dropout
        )
        self.graph_encoder = BidirectionalGraphEncoder(
            graph_hidden, int(model_config.get("graph_layers", 4)), dropout
        )
        self.graph_tokenizer = TargetConditionedGraphTokenizer(
            graph_hidden,
            llm_size,
            int(model_config.get("graph_tokens", 8)),
            dropout,
        )
        self.trigger_tokenizer = TriggerTokenizer(
            trigger_type_count, trigger_category_count, llm_size
        )
        self.decision_token = nn.Parameter(torch.empty(1, 1, llm_size))
        nn.init.normal_(self.decision_token, std=0.02)
        self.classifier = nn.Sequential(
            nn.LayerNorm(llm_size), nn.Linear(llm_size, num_classes)
        )
        self.max_new_tokens = int(
            model_config.get("max_new_tokens", MAX_GENERATION_TOKENS)
        )

        prompt = (
            "Classify the target transaction from the structured evidence "
            "and write JSON with label, a list of reason tags, and confidence."
        )
        prompt_ids = self.tokenizer(
            prompt, add_special_tokens=True, return_tensors="pt"
        )["input_ids"]
        self.register_buffer("prompt_ids", prompt_ids, persistent=False)
        self.move_structured_modules(torch.device("cuda", torch.cuda.current_device()))

    def move_structured_modules(self, device: torch.device) -> None:
        for module in (
            self.feature_tokenizer,
            self.graph_encoder,
            self.graph_tokenizer,
            self.trigger_tokenizer,
            self.classifier,
        ):
            module.to(device)
        self.decision_token.data = self.decision_token.data.to(device)
        self.prompt_ids = self.prompt_ids.to(device)

    def prefix_embeddings(
        self, batch: dict[str, Any]
    ) -> tuple[torch.Tensor, torch.Tensor]:
        graph = batch["graph"]
        node_states = self.graph_encoder(graph.x, graph.edge_index, graph.edge_attr)
        target_node_mask = (graph.x[:, 2] + graph.x[:, 3]).clamp_max(1.0)
        graph_tokens = self.graph_tokenizer(node_states, graph.batch, target_node_mask)
        feature_tokens = self.feature_tokenizer(
            batch["features"], batch["feature_present"]
        )
        trigger_token = self.trigger_tokenizer(
            batch["trigger_type"], batch["trigger_category"]
        )

        batch_size = batch["features"].size(0)
        prompt_ids = self.prompt_ids.expand(batch_size, -1)
        prompt_embeddings = self.llm.get_input_embeddings()(prompt_ids)
        dtype = prompt_embeddings.dtype
        decision_token = self.decision_token.expand(batch_size, -1, -1)
        inputs_embeds = torch.cat(
            (
                prompt_embeddings,
                feature_tokens.to(dtype),
                trigger_token.to(dtype),
                graph_tokens.to(dtype),
                decision_token.to(dtype),
            ),
            dim=1,
        )
        attention_mask = torch.ones(
            inputs_embeds.shape[:2], dtype=torch.long, device=inputs_embeds.device
        )
        return inputs_embeds, attention_mask

    def _decision_logits(
        self, hidden_states: torch.Tensor, decision_index: int
    ) -> torch.Tensor:
        return self.classifier(hidden_states[:, decision_index, :].float())

    def forward(self, batch: dict[str, Any]) -> torch.Tensor:
        inputs_embeds, attention_mask = self.prefix_embeddings(batch)
        outputs = self.llm(
            inputs_embeds=inputs_embeds,
            attention_mask=attention_mask,
            output_hidden_states=True,
            use_cache=False,
            return_dict=True,
        )
        return self._decision_logits(outputs.hidden_states[-1], -1)

    def forward_train(
        self,
        batch: dict[str, Any],
        target_ids: torch.Tensor,
        target_mask: torch.Tensor,
        generation_labels: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        prefix_embeds, prefix_mask = self.prefix_embeddings(batch)
        token_embed = self.llm.get_input_embeddings()
        target_embeds = token_embed(target_ids).to(dtype=prefix_embeds.dtype)
        inputs_embeds = torch.cat((prefix_embeds, target_embeds), dim=1)
        attention_mask = torch.cat((prefix_mask, target_mask), dim=1)
        outputs = self.llm(
            inputs_embeds=inputs_embeds,
            attention_mask=attention_mask,
            output_hidden_states=True,
            use_cache=False,
            return_dict=True,
        )
        prefix_length = prefix_embeds.size(1)
        class_logits = self._decision_logits(
            outputs.hidden_states[-1], prefix_length - 1
        )
        generation_logits = outputs.logits[:, prefix_length - 1 : -1, :]
        generation_loss = torch.nn.functional.cross_entropy(
            generation_logits.reshape(-1, generation_logits.size(-1)),
            generation_labels.reshape(-1),
            ignore_index=-100,
        )
        return class_logits, generation_loss

    @torch.no_grad()
    def classify_and_generate(
        self, batch: dict[str, Any], max_new_tokens: int | None = None
    ) -> tuple[torch.Tensor, list[str]]:
        self.eval()
        max_new_tokens = int(max_new_tokens or self.max_new_tokens)
        prefix_embeds, attention_mask = self.prefix_embeddings(batch)
        token_embed = self.llm.get_input_embeddings()
        eos_id = self.tokenizer.eos_token_id
        batch_size = prefix_embeds.size(0)
        finished = torch.zeros(
            batch_size, dtype=torch.bool, device=prefix_embeds.device
        )
        generated: list[list[int]] = [[] for _ in range(batch_size)]

        outputs = self.llm(
            inputs_embeds=prefix_embeds,
            attention_mask=attention_mask,
            output_hidden_states=True,
            use_cache=True,
            return_dict=True,
        )
        class_logits = self._decision_logits(outputs.hidden_states[-1], -1)
        past = outputs.past_key_values
        next_ids = outputs.logits[:, -1, :].argmax(dim=-1)
        for _ in range(max_new_tokens):
            for index, token_id in enumerate(next_ids.tolist()):
                if finished[index]:
                    continue
                generated[index].append(token_id)
                if token_id == eos_id:
                    finished[index] = True
            if bool(finished.all()):
                break
            step_mask = (~finished).long().unsqueeze(1)
            attention_mask = torch.cat((attention_mask, step_mask), dim=1)
            step_embeds = (
                token_embed(next_ids).unsqueeze(1).to(dtype=prefix_embeds.dtype)
            )
            outputs = self.llm(
                inputs_embeds=step_embeds,
                attention_mask=attention_mask,
                past_key_values=past,
                use_cache=True,
                return_dict=True,
            )
            past = outputs.past_key_values
            next_ids = outputs.logits[:, -1, :].argmax(dim=-1)

        texts = []
        for tokens in generated:
            if eos_id in tokens:
                tokens = tokens[: tokens.index(eos_id)]
            texts.append(self.tokenizer.decode(tokens, skip_special_tokens=True))
        return class_logits, texts

    @torch.no_grad()
    def generate_json(
        self, batch: dict[str, Any], max_new_tokens: int | None = None
    ) -> list[str]:
        return self.classify_and_generate(batch, max_new_tokens)[1]
