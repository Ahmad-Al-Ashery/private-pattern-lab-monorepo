"""Download AMLNet (AUD) and write the OMR copy with txn ids that merge_pipeline reads.

INPUT/AMLNet_August 2025.csv          the Zenodo download, AUD
INPUT/AMLNet_August Thawani 2025.csv  amounts in OMR, one uuid4 txn_id per row (config.AMLNET_CSV)

Nothing runs when the OMR copy exists, so a rerun keeps the same txn ids.
"""

from pathlib import Path
from uuid import uuid4

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
URL = "https://zenodo.org/records/16736515/files/AMLNet_August%202025.csv?download=1"
RAW = ROOT / "INPUT" / "AMLNet_August 2025.csv"
OMR = ROOT / "INPUT" / "AMLNet_August Thawani 2025.csv"
AUD_TO_OMR = 0.27476999999999996


def download() -> None:
    if RAW.exists():
        print(f"AMLNet download exists: {RAW}")
        return
    RAW.parent.mkdir(parents=True, exist_ok=True)
    partial = RAW.with_name(RAW.name + ".partial")
    with requests.get(URL, timeout=120, stream=True) as response:
        response.raise_for_status()
        with partial.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1 << 20):
                handle.write(chunk)
    partial.replace(RAW)
    print(f"Downloaded: {RAW}")


def convert() -> None:
    if OMR.exists():
        print(f"AMLNet OMR copy exists: {OMR}")
        return
    df = pd.read_csv(RAW)
    pattern = (
        r"datetime\.datetime\(" r"(\d+),\s*(\d+),\s*(\d+),\s*" r"(\d+),\s*(\d+),\s*(\d+)"
    )
    parts = df["metadata"].str.extract(pattern)
    parts.columns = ["year", "month", "day", "hour", "minute", "second"]
    parts = parts.apply(pd.to_numeric, errors="coerce")
    # Rows whose metadata has no parsable timestamp are dropped.
    keep = pd.to_datetime(parts, utc=True, errors="coerce").notna()
    df = df[keep].copy()
    for column in ("amount", "oldbalanceOrg", "newbalanceOrig"):
        df[column] = df[column] * AUD_TO_OMR
    df["txn_id"] = [str(uuid4()) for _ in range(len(df))]
    partial = OMR.with_name(OMR.name + ".partial")
    df.to_csv(partial, index=False)
    partial.replace(OMR)
    print(f"Wrote {len(df):,} rows in OMR: {OMR}")


if __name__ == "__main__":
    if OMR.exists():
        # The OMR copy is all merge_pipeline reads; the AUD download is only its source.
        print(f"AMLNet OMR copy exists: {OMR}")
    else:
        download()
        convert()
