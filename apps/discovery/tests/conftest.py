"""Put the app and the benchmark code on sys.path, and point the benchmark cache at a temp dir.

The benchmark reads BENCHMARK_DATA_DIR / BENCHMARK_CACHE_DIR at import time, so they are set
here, before any test imports ``common``.
"""

import os
import sys
import tempfile
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
BENCH = APP.parent / "benchmark"
sys.path[:0] = [str(APP), str(BENCH)]

_TMP = Path(tempfile.mkdtemp(prefix="discovery-test-"))
os.environ["BENCHMARK_DATA_DIR"] = str(_TMP / "work" / "data")
os.environ["BENCHMARK_CACHE_DIR"] = str(_TMP / "work" / "cache")
os.environ.setdefault("HASH_SECRET", "test-secret-not-real")
for k in ("HASH_COLUMNS", "KEEP_COLUMNS", "CH_TABLE", "CH_MAX_THREADS", "DISCOVERY_TZ"):
    os.environ.pop(k, None)
