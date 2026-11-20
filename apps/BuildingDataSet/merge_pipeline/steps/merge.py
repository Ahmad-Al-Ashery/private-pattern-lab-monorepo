"""Step 5: stack both sources into the final tables.

Transactions share no txn_id, so they are a vertical concat (a disjoint
union), not a join: no row of one source changes the other. The only rewrite
is PhantomLedger's hashed ip_address -> its synthetic IPv4.

AMLNet has no account tables. PhantomLedger account labels are already
written to output by phantomledger_label; this step does not copy them.

    output/transactions.parquet    features   key txn_id
    output/txn_labels.parquet      labels     key txn_id

    python3 -m steps.merge
    python3 -m steps.merge --chunk
    python3 -m steps.merge --chunk --chunk-size 2
"""

import argparse
from pathlib import Path

import polars as pl
from polars.io.partition import FileProviderArgs

import config
from common.io import clear, scan, sources, write
from common.schema import TXN_FEATURES, TXN_LABELS

MILLION = 1_000_000


def with_resolved_ips(txns: pl.LazyFrame) -> pl.LazyFrame:
    ip_map = pl.scan_parquet(config.IP_MAP).rename({"ip_id": "ip_address"})
    return (
        txns.join(ip_map, on="ip_address", how="left", maintain_order="left")
        .with_columns(pl.col("ip").alias("ip_address"))
        .drop("ip")
    )


def stack(name: str, schema: dict) -> pl.LazyFrame:
    frames = []
    for partner, folder in sources().items():
        lf = scan(folder, name)
        if name == config.TXNS and partner == config.PL_PARTNER:
            lf = with_resolved_ips(lf)
        frames.append(lf.select(list(schema)).cast(schema))
    return pl.concat(frames, how="vertical")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--chunk",
        action="store_true",
        help="write each table as a folder of parquet parts",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=1,
        metavar="N",
        help="rows per part, in millions (default: 1)",
    )
    args = parser.parse_args()
    if args.chunk_size < 1:
        parser.error("--chunk-size must be an integer >= 1")
    part_rows = args.chunk_size * MILLION

    for name, schema in [
        (config.TXNS, TXN_FEATURES),
        (config.TXN_LABELS, TXN_LABELS),
    ]:
        frame = stack(name, schema)
        path = config.OUTPUT / name
        if args.chunk:
            print(f"chunking {name} at {part_rows:,} rows")
            clear(path)

            frame.sink_parquet(
                pl.PartitionBy(
                    path,
                    max_rows_per_file=part_rows,
                    approximate_bytes_per_file=None,
                    file_path_provider=lambda args: f"{path}/{args.index_in_partition:08d}.parquet",
                )
            )
        else:
            clear(path)
            write(frame, path)


if __name__ == "__main__":
    main()
