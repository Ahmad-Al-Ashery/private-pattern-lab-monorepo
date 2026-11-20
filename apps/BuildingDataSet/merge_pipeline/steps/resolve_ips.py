"""Step 4: one synthetic public IPv4 per PhantomLedger ip_id, never one AMLNet uses.

PhantomLedger carries only a hashed ip_id, which cannot be reversed. Each
distinct id gets its own address (shared ids stay shared). Any candidate
address that already appears in AMLNet is skipped and the next one is drawn,
so the two sources never share an IP by accident.
"""

import polars as pl

import config
from common import ip
from common.io import scan, write


def main() -> None:
    amlnet = (
        scan(config.AMLNET_STAGING, config.TXNS)
        .select(ip.to_int(pl.col("ip_address")).alias("ip_int"))
        .drop_nulls()
        .unique()
        .collect()
        .get_column("ip_int")
    )
    ids = (
        scan(config.PL_STAGING, config.TXNS)
        .select(pl.col("ip_address").alias("ip_id"))
        .drop_nulls()
        .unique()
        .collect()
        .get_column("ip_id")
    )
    table = ip.allocate(ids, amlnet)

    if table.get_column("ip").is_duplicated().any():
        raise AssertionError("two ip_ids share one synthetic IP")
    clash = table.join(pl.DataFrame({"ip_int": amlnet}), on="ip_int", how="semi").height
    if clash:
        raise AssertionError(f"{clash} synthetic IPs collide with AMLNet")

    write(table.select("ip_id", "ip"), config.IP_MAP)
    print(
        f"{table.height:,} PhantomLedger ip_ids mapped; {amlnet.len():,} AMLNet IPs avoided"
    )


if __name__ == "__main__":
    main()
