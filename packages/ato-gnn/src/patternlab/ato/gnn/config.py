"""Paths, graph schema and defaults shared by every stage."""

from __future__ import annotations

import os
from pathlib import Path

# The project directory (apps/training/ATO); stages run from there.
ROOT = Path(os.environ.get("ATO_PROJECT_DIR") or Path.cwd())
ARTIFACTS = ROOT / "artifacts"
DEFAULT_CSV = Path(os.environ.get("ATO_CSV") or ROOT / "rba-dataset.csv")

STORE_DIR = ARTIFACTS / "store"
SAMPLE_DIR = ARTIFACTS / "sample"
REORDER_DIR = ARTIFACTS / "reorder"
CONTEXT_DIR = ARTIFACTS / "context"
INSPECT_DIR = ARTIFACTS / "inspect"
MODELS_DIR = ARTIFACTS / "models"  # one sub-directory per model: gnn, xgb, gb
EVAL_DIR = ARTIFACTS / "evaluate"

SEED = 42
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

# Cross-validation: for fold k, "test" = fold k, "val" = the inner-validation groups of the other folds
# (calibration + thresholds), "train" = everything else.
PARTS = ("train", "val", "test")

# Categorical columns that become entity nodes. The store keeps them as int32 codes (-1 = missing),
# assigned by descending frequency so that "top-k vocabulary" is simply "code < k".
ENTITY_TYPES = ("ip", "asn", "country", "region", "city", "ua", "browser", "os", "device")
CODE_COLUMNS = ("user", *ENTITY_TYPES)

# Learned-embedding vocabulary per entity type (0 = no identity embedding, structure/statistics only).
# With ~100 ATO logins, identity embeddings of ASN / country memorise "attacker ASNs" seen in training
# (the first run's false positives were exactly those ASNs), so only small, generic vocabularies keep one.
EMBED_TOP_K = {
    "ip": 0,
    "asn": 0,
    "country": 0,
    "region": 0,
    "city": 0,
    "ua": 0,
    "browser": 64,
    "os": 64,
    "device": 8,
}

NODE_TYPES = ("session", "account", *ENTITY_TYPES)

# (src, relation, dst). The login row ("session") hangs off its account and points to its IP and UA;
# the IP / UA nodes are linked to their parents (ASN, city -> region -> country, browser, OS, device).
# Reverse edges ("rev_<relation>") are added when the graph is built so messages flow both ways.
EDGE_TYPES = (
    ("account", "logged_in", "session"),
    ("session", "from_ip", "ip"),
    ("session", "with_ua", "ua"),
    ("ip", "in_asn", "asn"),
    ("ip", "in_city", "city"),
    ("city", "in_region", "region"),
    ("region", "in_country", "country"),
    ("asn", "in_country", "country"),
    ("ua", "has_browser", "browser"),
    ("ua", "has_os", "os"),
    ("ua", "has_device", "device"),
)
