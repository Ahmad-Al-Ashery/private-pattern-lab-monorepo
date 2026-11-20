"""Paths, connection settings and the labelling policy shared by every step.

Every path can be redirected with an environment variable, so a test run can
point staging and reports at another data folder (PIPELINE_DATA), the final
tables at another folder (PIPELINE_OUTPUT), or the input file.
"""

import os
from pathlib import Path

import polars as pl

# ~40M transactions: run every lazy query on the streaming engine, in batches.
pl.Config.set_engine_affinity("streaming")

ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

DATA = Path(os.environ.get("PIPELINE_DATA", ROOT / "data"))
STAGING = DATA / "staging"
# Final tables (transactions, txn labels, account labels). Staging and reports
# stay under DATA. PIPELINE_OUTPUT redirects this folder.
OUTPUT = Path(os.environ.get("PIPELINE_OUTPUT", ROOT.parent / "OUTPUT"))
REPORTS = DATA / "reports"

AMLNET_STAGING = STAGING / "amlnet"
PL_STAGING = STAGING / "phantomledger"
PL_RAW = PL_STAGING / "raw"
PL_RAW_TXNS = PL_RAW / "transactions"  # one parquet part per txn-number chunk
IP_MAP = STAGING / "ip_map.parquet"

# File names used for both sources in staging and for the merged output.
TXNS = "transactions.parquet"
TXN_LABELS = "txn_labels.parquet"
ACCOUNTS = "accounts.parquet"
ACCOUNT_LABELS = "account_labels.parquet"

# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

AMLNET_CSV = Path(
    os.environ.get(
        "AMLNET_CSV", ROOT.parent / "INPUT" / "AMLNet_August Thawani 2025.csv"
    )
)

PG_URI = os.environ.get(
    "PL_PG_URI", "postgresql://postgres@127.0.0.1:5432/phantomledger"
)
PG_SCHEMA = "mule_temporal"
# The simulator's audit ledger: one row per payment, row_seq = the number in
# the mule_temporal event id (T000000000123 -> 123). Labels only, never features.
AUDIT_TABLE = "public.transactions"
CHUNK_ROWS = int(os.environ.get("PL_CHUNK_ROWS", "5_000_000"))

# ---------------------------------------------------------------------------
# Currency (everything ends up in OMR)
# ---------------------------------------------------------------------------

AUD_TO_OMR = 0.27477  # rate used in 1-AML-NEt.ipynb
USD_TO_OMR = 0.3844382  # PhantomLedger amounts are simulator USD
CURRENCY = "OMR"


def amlnet_to_omr(path: Path) -> float:
    """AMLNet exports named '...Thawani...' are already OMR; the plain one is AUD."""
    return 1.0 if "thawani" in path.name.lower() else AUD_TO_OMR


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

AMLNET_PARTNER = "AMLNET-2025"
PL_PARTNER = "PhantomLedger"

# ---------------------------------------------------------------------------
# PhantomLedger labelling policy
# ---------------------------------------------------------------------------

# Audit fraud_type values that mean money laundering. Everything else that is
# non-empty (scam_gift_card, scam_impostor, txn_fraud_*) is fraud but not
# laundering, so it is dropped.
LAUNDER_FRAUD_TYPES = ["launder_ring", "launder_solo"]

# Audit channel -> AMLNet typology. Only fraud_* channels carry a typology.
# Adjust after reading reports/typology_profile.csv: map each channel to the
# AMLNet class it behaves like, not the one with the closest name.
TYPOLOGY_BY_CHANNEL = {
    "fraud_structuring": "structuring",
    "fraud_layering_in": "layering",
    "fraud_layering_hop": "layering",
    "fraud_cycle": "layering",
    "fraud_funnel_in": "layering",
    "fraud_funnel_out": "layering",
    "fraud_scatter_gather_split": "layering",
    "fraud_scatter_gather_merge": "layering",
    "fraud_mule_in": "layering",
    "fraud_mule_forward": "layering",
    "fraud_bipartite": "layering",
    "fraud_classic": "layering",
    "fraud_layering_out": "integration",
    "fraud_invoice": "integration",
}

TYPOLOGIES = ["normal", "layering", "structuring", "integration"]

# Ring cover traffic: built to look legitimate, so it is neither clean nor laundering.
DROP_CHANNEL_PREFIXES = ["camouflage_"]

# Fee and interest postings to the bank's income ledgers (account_type gl).
GL_ACCOUNT_TYPE = "gl"

# ---------------------------------------------------------------------------
# Synthetic IPv4 for PhantomLedger's hashed ip_id
# ---------------------------------------------------------------------------

# 11.0.0.0 - 99.255.255.255: public unicast with no private, loopback, CGNAT or
# multicast range inside it. Addresses AMLNet already uses are skipped.
IP_BASE = 11 << 24
IP_SPAN = 89 << 24
IP_STEP = 2_654_435_761  # coprime with IP_SPAN, spreads consecutive ids
