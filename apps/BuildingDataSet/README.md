# AMLNet + PhantomLedger merge pipeline

Builds one AML dataset from two synthetic sources, with **two separate targets**:

- **Transactions**: `is_laundering` and `typology` (normal / layering / structuring / integration), from AMLNet and PhantomLedger.
- **Accounts**: `is_mule`, `mule_ring_id`, `onset_time`, from PhantomLedger only. AMLNet has no mule labels, so its accounts are `is_mule = null` (unknown), never 0.

Features and labels are written to **separate files**, joined on `txn_id` / `account_id`. Ring ids (`launder_ring_id`, `mule_ring_id`) are labels, not features.

## Run

```sh
python run.py BuildingDataSet ./run.sh          # from the repo root: all steps
python run.py BuildingDataSet ./run.sh --ato    # all steps, and download the ATO login dataset
```

`run.sh` runs three stages from this folder:

1. `1-AML-NET.py` downloads AMLNet (AUD) to `INPUT/AMLNet_August 2025.csv` and writes the OMR copy with one `txn_id` per row to `INPUT/AMLNet_August Thawani 2025.csv`. Nothing runs when the OMR copy exists, so the txn ids stay stable across runs.
2. `PhantomLedger/run.sh` starts the Postgres container and generates the 2025 mule-temporal ledger. It needs Docker, g++-14 and the libpq headers it names.
3. `merge_pipeline/run.sh` runs the seven steps below. A step name starts there instead: `./run.sh merge`.

Settings come from `env/BuildingDataSet.env` at the repo root (copy `env/BuildingDataSet.env.example`).

| Variable | Default |
|---|---|
| `AMLNET_CSV` | `INPUT/AMLNet_August Thawani 2025.csv` |
| `PL_PG_URI` | `postgresql://postgres@127.0.0.1:5432/phantomledger` |
| `PL_CHUNK_ROWS` | `5000000` transactions per extraction chunk |
| `PIPELINE_DATA` | `merge_pipeline/data` |
| `PIPELINE_OUTPUT` | `OUTPUT` |

`--ato` (or `ato`) can sit anywhere in the arguments. Other arguments are still the merge-pipeline step name, for example `./run.sh merge --ato`.

## Account-takeover login data (optional)

`--ato` also downloads the synthesized login dataset from [Zenodo 6782156](https://zenodo.org/records/6782156) (Wiefling et al., *Login Data Set for Risk-Based Authentication*). It is not an input to the AML merge. The archive is about 1.1 GB; `rba-dataset.csv` inside it is about 9.1 GB. The CSV includes an `Is Account Takeover` column.

| Path | Contents |
|---|---|
| `OUTPUT/rba-dataset.csv` | Login attempts |
| `OUTPUT/ato/` | Original `rba-dataset.zip`, plus `images/`, `LICENSE`, `README.md`, and `RESULTS.md` |

`OUTPUT` follows `PIPELINE_OUTPUT` when that variable is set.

## Flow

```mermaid
flowchart TD
    subgraph A["1 · amlnet_prepare"]
        A1["AMLNet CSV"]
        A2["Parse whitelisted metadata only<br/>timestamp · location · device type/os · ip · payment_method"]
        A3["Currency: '…Thawani…' already OMR<br/>else AUD × 0.27477"]
        A4["Txn label = laundering_typology<br/>Accounts: is_mule = NULL"]
        A1 --> A2 --> A3 --> A4
    end

    subgraph P["PhantomLedger"]
        P1[("Postgres<br/>mule_temporal.mt_* + public.transactions (audit)")]
        P2["2 · phantomledger_extract<br/>chunks of txn numbers; events + edges + devices<br/>+ audit row with same row_seq"]
        P3["3 · phantomledger_label<br/>verify audit link (ts + amount) or stop"]
        P4{"fraud_type + channel"}
        P5["launder_* + mapped fraud_* channel → typology"]
        P6["launder_* + other channel → kept, typology null (reported)"]
        P7["DROP: scams / txn fraud · fraud_* without fraud_type<br/>camouflage_* · GL fee/interest postings"]
        P8["everything else → normal"]
        P9["Accounts: is_mule, mule_ring_id from mt_Account<br/>onset = first laundering payment<br/>no onset → first kept txn (onset_imputed)"]
        P1 --> P2 --> P3 --> P4
        P4 --> P5 & P6 & P7 & P8
        P3 --> P9
    end

    R["4 · resolve_ips<br/>one IPv4 per ip_id, skipping every AMLNet IP"]
    M["5 · merge<br/>vertical concat (no shared ids)"]
    A4 --> R
    P5 & P6 & P8 --> R
    P9 --> M
    R --> M
    M --> O1[/"transactions.parquet + txn_labels.parquet"/]
    M --> O2[/"accounts.parquet + account_labels.parquet"/]
    O1 & O2 --> C["6 · checks"]
    O1 --> F["7 · profile_typologies → review TYPOLOGY_BY_CHANNEL"]
```

## How a PhantomLedger transaction is labelled

`steps/phantomledger_label.py` (`decide`) gives every extracted transaction one `decision`. The `when` chain is first match wins: a row stops at the first condition that is true. Rows whose decision starts with `drop:` are left out of the staging tables. The other three decisions are kept.

`mapped` is the audit channel (`sim_channel`) looked up in `config.TYPOLOGY_BY_CHANNEL`. A hit is `structuring`, `layering`, or `integration`. A miss is null. That value is written on the row as `typology`. Only the first two branches read it.

```text
each raw transaction
        |
        +-- fraud_type = column fraud_type
        +-- channel    = column sim_channel
        +-- gl         = the literal "gl"
        |
        +-- launder    = fraud_type is launder_ring or launder_solo
        |
        +-- camouflage = channel starts with "camouflage_"
        |
        +-- mapped     = channel looked up in TYPOLOGY_BY_CHANNEL
        |                hit  -> structuring | layering | integration
        |                miss -> null
        |
        +-- src_type   = account_type of src_account
        +-- dst_type   = account_type of dst_account
        |
        v
write onto the row:
  src_type, dst_type, typology = mapped
        |
        v
 launder and mapped is not null?
        |
       yes --> decision = laundering
        |
        no
        v
 launder and mapped is null?
        |
       yes --> decision = laundering_unmapped_channel
        |
        no
        v
 fraud_type is some other non-null value?
 (scam_gift_card, scam_impostor, txn_fraud_*)
        |
       yes --> decision = drop:non_laundering_fraud
        |
        no
        v
 channel starts with "fraud_"?
        |
       yes --> decision = drop:fraud_channel_without_fraud_type
        |
        no
        v
 camouflage?
        |
       yes --> decision = drop:camouflage
        |
        no
        v
 src_type == gl  or  dst_type == gl?
 (fee or interest posting to a bank income ledger, GL00000001–GL00000004)
        |
       yes --> decision = drop:gl_posting
        |
        no
        v
 decision = normal
```

`launder_solo` is in the allow-list so a future export that emits it is kept. The current generator stamps every laundering row `launder_ring` and never writes `launder_solo`. `txn_fraud_solo` is a different label (card fraud and account takeover) and is dropped with the other non-laundering fraud types.

A `gl` account is a bank income ledger, not a customer. In the simulator its id is `GL00000001` (card interest), `GL00000002` (card late fees), `GL00000003` (overdraft fees), or `GL00000004` (credit-line interest). The mule-temporal export pseudonymizes that id and sets `account_type` to `gl`; the drop compares that type, not the id prefix.

## Output

| File | Key | Contents |
|---|---|---|
| `transactions.parquet` | `txn_id` | `partner`, time, OMR amount, type/rail/channel, payer, payee and its type, Zelle tokens, device id/type/os, IP, location |
| `txn_labels.parquet` | `txn_id` | `is_laundering`, `typology`, `typology_native` (`amlnet:…` / `pl:fraud_…`), `fraud_type`, `launder_ring_id` |
| `accounts.parquet` | `account_id` | `partner`, `account_type`, `is_external`, `first_seen_time` |
| `account_labels.parquet` | `account_id` | `is_mule`, `mule_ring_id`, `onset_time`, `onset_imputed`, `in_laundering_txn` |

## Decisions and where to change them

- **Typology mapping** (`config.TYPOLOGY_BY_CHANNEL`). AMLNet labels are used as-is; PhantomLedger channels are mapped by judgement. After a run, compare rows in `reports/typology_profile.csv` and move a channel to the AMLNet class it *behaves* like. `typology_native` keeps the original either way.
- **The audit link.** Labels come from `public.transactions`, joined on `row_seq` = the number in `T000000000123`. Step 3 refuses to run unless every event has its audit row with the same timestamp and amount; if the audit table is from another run, regenerate.
- **Mules are never dropped.** A mule with no laundering payment keeps its transactions; its onset is its first kept transaction (`onset_imputed = True`). A mule with no transactions at all has `onset_time = null`.
- **Account context comes from the transactions** (device, IP, token per payment). The `mt_*Uses*` / ownership association tables are not extracted.
- **IPs.** PhantomLedger only has a hashed `ip_id`. Each id gets its own address in 11.0.0.0–99.255.255.255; any address AMLNet already uses is skipped, so the sources never share an IP.

## Leakage to keep out of training

- AMLNet `metadata` contains the answer on laundering rows (`layering`, `structuring`, `integration_info`, `sophistication` keys). Only the whitelisted fields above are parsed; `risk_indicators` is also left out.
- Columns that reveal the source: `partner`, `txn_type` (DEBIT/EFTPOS/TRANSFER… vs payment/zelle), `transfer_type`, `channel`, `account_type`, `payee_account_type`, tokens, location (null for PhantomLedger), `device_os` (null for PhantomLedger). In AMLNet, laundering only ever appears on `txn_type` TRANSFER/PAYMENT. Exclude these from typology features, or evaluate per source.
- The mule model trains on PhantomLedger accounts only, with features built strictly before each seed time.

## Scale

Tested on a 41M-transaction synthetic run (40M PhantomLedger + AMLNet): steps 3–7 take about 40 s and peak at ~7.7 GB RAM. Extraction time depends on Postgres: each chunk does one sequential scan per table (`PL_CHUNK_ROWS` trades scans for memory).
