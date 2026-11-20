# Data directory

Place the dataset splits here:

- `train.jsonl`
- `validation.jsonl`
- `test.jsonl`

The current training file is `amlnet_thawani_list_reasons.jsonl`. Split it first.
The splitter keeps every `entity_id` in one split and stratifies entities by
their rarest label:

```bash
python tools/split_jsonl.py --input data/amlnet_thawani_list_reasons.jsonl --output-directory data
```

Each non-empty line must be one complete JSON object. Training supervises
`output.label`, `output.reason` (a list of short tags), and `output.confidence`.
`output.updates` is optional: when present it maps earlier same-entity AML
`trigger_id`s to the current confidence. Empty `{}` and a missing `updates` key
are both valid.

Example reason tags:

```json
"reason": ["not_same_day_passthrough", "split_count_not_raised", "velocity_within_ceiling"]
```

The supplied `input.tx.inflow_chain` is treated as already filtered upstream.
The loader does not apply the one-month or 0.2x–5x selection rule.

The legacy child representation is supported:

```text
[child_id, seconds_from_target, parent_to_child_amount,
 child_to_parent_amount, children]
```

For unambiguous production data, add this beside `input.tx` and `input.trigger`:

```json
"target_edge": {"source": "C348", "destination": "C1882"}
```

If it is absent, the loader infers the unique zero-time edge whose directional
amount equals `input.tx.amount`. Mirrored roots are deduplicated automatically.
