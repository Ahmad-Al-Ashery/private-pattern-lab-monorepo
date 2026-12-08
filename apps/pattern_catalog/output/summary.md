# Pattern catalog — 2026-12-08

- Output: `/home/hack/Desktop/Delete/10/apps/pattern_catalog/output/patterns.parquet`
- Library version: `v0.1-2026-12-08 (lance v6)`
- Embedding model: `BAAI/bge-small-en-v1.5`
- Dedupe circuit: `cosine` · threshold 0.90, related (parent/child, sibling) 0.95 · Leiden + medoid (resolution 1)
- Category: v3 Category, k=5, min confidence 0.60, leave-one-out excluding relatives

| Metric | Value |
|---|---:|
| Total rows | 1,637 |
| Unique patterns | 1,614 |
| Duplicate groups | 21 |
| Rows marked duplicate | 23 |
| Duplicate pairs (of which parent/child or sibling) | 24 (0) |
| kNN agrees with v3 label (leave-one-out) | 19.6% of 1,637 |
| … among rows over the confidence cut | 64.1% of 78 |
| Auto-placed (confident and, for v3, agreeing) | 3.1% (50 / 1,637) |
| Needs review | 1,587 |
| Median confidence | 0.319 |

| Source | Rows | Duplicates | Needs review |
|---|---:|---:|---:|
| v3 | 1,637 | 23 | 1,587 |

| Family | Categories | Patterns | kNN agreement | Auto-placed |
|---|---:|---:|---:|---:|
| Account takeover and identity | 3 | 77 | 2.6% | 0.0% |
| Agent, branch and insider | 2 | 54 | 16.7% | 0.0% |
| Business and corporate fraud | 14 | 40 | 10.0% | 0.0% |
| Cross-cutting gaps (tax, TF, sanctions, BEC, cheque, elder, telecom) | 2 | 79 | 8.9% | 0.0% |
| Insider and employee fraud | 2 | 61 | 47.5% | 6.6% |
| Insurance, government and healthcare | 11 | 48 | 4.2% | 0.0% |
| Lending, credit and trade finance | 11 | 107 | 17.8% | 3.7% |
| Markets and corporate fraud | 6 | 102 | 20.6% | 0.0% |
| Merchant and e-commerce | 5 | 154 | 25.3% | 2.6% |
| Money laundering and illicit finance | 26 | 348 | 5.2% | 0.0% |
| Payments: UPI, cards, ATM, wallets | 16 | 247 | 14.2% | 0.4% |
| Regional: US and GCC | 1 | 38 | 18.4% | 0.0% |
| Scams (authorised push payment) | 3 | 108 | 22.2% | 0.9% |
| Textbook and behavioural analytics | 1 | 134 | 68.7% | 26.1% |
| Trade and commerce fraud | 5 | 40 | 32.5% | 2.5% |
