# Entity resolution

Each transaction resolves to a typed origin and destination, `TYPE:id`, and records which column produced it. The rules below are the contract (agreed 21 Sep). **Today** marks where `patternlab.aml.etl.clickhouse` differs.

## POS / ACH_DEBIT destination

Use the first non-empty column:

1. `ACCOUNT:payee_account_number`
2. `ACCOUNT:counter_account_number`
3. `MERCHANT:card_acceptor_id`
4. `MERCHANT_TEXT:<hash of normalized card_acceptor_name_location>`. This is a fallback alias only, never equal to a merchant id. Keep `raw_merchant_text` and `normalized_merchant_name` as attributes.
5. Otherwise the destination is unknown and left empty.

Store `destination_source` (the column used) and `destination_resolution_level` (`account`, `merchant_id`, `merchant_text`, `unknown`).

**Today:** ACH_DEBIT uses `merchant_name` as a full `MERCHANT:` id at step 4. POS has no rule of its own, so it gets the default order and has no text fallback. Only `nameDest_source` is stored; there is no resolution level.

## LOAD (wallet top-up) destination

1. `WALLET:wallet_id`
2. `ACCOUNT:account_id`
3. `CUSTOMER:customer_id`, with `destination_resolution_level = customer_fallback`

Do not leave it empty when the customer is the only anchor, because the customer still needs history and scoring. But a customer fallback is weaker than wallet or account resolution.

**Today:** the order matches. `customer_fallback` is not marked.

## CARD is not CUSTOMER

- `CARD:<pan_token>` and `CUSTOMER:<customer_id>` are separate entities, each with its own history. They are linked by an ownership edge, `CUSTOMER -owns-> CARD`.
- History lookups use each entity's own column: card by PAN token, customer by `customer_id`, account by account id, wallet by `wallet_id`.
- Raw PAN never appears in any output. Use a token or a masked value only.

**Today:** CARD ids are built from raw `primary_account_number`. Tokenize them before any output leaves the pipeline.

## Fields Thawani and NSDL are missing

The Thawani column is what the loader does not read today (`SELECT_COLS`). Whether each one exists in the source still needs confirming. The NSDL column is not covered anywhere in this repo.

| Needed for | Field | Thawani | NSDL |
|---|---|---|---|
| POS text fallback | `card_acceptor_name_location` | not read | to confirm |
| CARD id without raw PAN | `pan_token` (or masked PAN) | missing; only `primary_account_number` | to confirm |
| CUSTOMER -owns-> CARD edge | card-to-customer link | only `customer_id` on the same row | to confirm |
| POS rule | a `txn_type` value for POS | not handled as its own type | to confirm |
| Resolution traceability | `destination_resolution_level` | not produced | not produced |
