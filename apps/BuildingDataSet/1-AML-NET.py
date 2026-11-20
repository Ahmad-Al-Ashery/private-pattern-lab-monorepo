from pathlib import Path
from uuid import uuid4

import pandas as pd
import requests

url = "https://zenodo.org/records/16736515/files/AMLNet_August%202025.csv?download=1"
output = Path(
    "/home/hack/Desktop/raptorx/projects/BuildingDataSet/INPUT/AMLNet_August Thawani 2025.csv"
)

response = requests.get(url, timeout=120)
response.raise_for_status()
output.write_bytes(response.content)

print(f"Downloaded: {output.resolve()}")
AML_NET_CSV = Path("INPUT/AMLNet_August Thawani 2025.csv")
df = pd.read_csv(AML_NET_CSV)
pattern = (
    r"datetime\.datetime\(" r"(\d+),\s*(\d+),\s*(\d+),\s*" r"(\d+),\s*(\d+),\s*(\d+)"
)

parts = df["metadata"].str.extract(pattern)
parts.columns = ["year", "month", "day", "hour", "minute", "second"]
parts = parts.apply(pd.to_numeric, errors="coerce")

df["timestamp"] = pd.to_datetime(parts, utc=True, errors="coerce")
df.dropna(subset=["timestamp"], inplace=True)
df["timestamp"].max(), df["timestamp"].min()
australian_to_omani_rial = 0.27476999999999996
df["amount"] = df["amount"] * australian_to_omani_rial
df["oldbalanceOrg"] = df["oldbalanceOrg"] * australian_to_omani_rial
df["newbalanceOrig"] = df["newbalanceOrig"] * australian_to_omani_rial
df["txn_id"] = df.apply(lambda x: str(uuid4()), axis=1)
df.to_csv(
    "OUTPUT/AMLNet_August Thawani 2025.csv",
    index=False,
)