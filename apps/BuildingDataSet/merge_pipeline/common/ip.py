"""IPv4 text <-> integer, and the synthetic address allocator."""

import math

import polars as pl

import config


def to_int(ip: pl.Expr) -> pl.Expr:
    """Dotted IPv4 -> Int64; null when the text is not four octets 0-255."""
    octets = ip.str.split_exact(".", 3)
    parts = [octets.struct.field(f"field_{i}").cast(pl.Int64, strict=False) for i in range(4)]
    valid = pl.all_horizontal(p.is_between(0, 255) for p in parts)
    value = parts[0] * (1 << 24) + parts[1] * (1 << 16) + parts[2] * (1 << 8) + parts[3]
    return pl.when(valid).then(value)


def to_dotted(n: pl.Expr) -> pl.Expr:
    return pl.concat_str(
        [((n // (1 << shift)) % 256).cast(pl.String) for shift in (24, 16, 8, 0)],
        separator=".",
    )


def allocate(ids: pl.Series, taken: pl.Series) -> pl.DataFrame:
    """Give each distinct id its own public IPv4 that is not in `taken` (Int64 IPs).

    Candidate k is (k * IP_STEP) mod IP_SPAN + IP_BASE. IP_STEP and IP_SPAN are
    coprime, so candidates never repeat. Candidates that collide with `taken`
    are skipped and the next one is used, so drawing len(ids) + len(taken)
    candidates always leaves enough. Ids are sorted first: same input, same map.
    """
    assert math.gcd(config.IP_STEP, config.IP_SPAN) == 1
    ids = ids.drop_nulls().unique().sort()
    need = ids.len() + taken.len()
    if need > config.IP_SPAN:
        raise ValueError("not enough synthetic IPv4 space")

    candidates = (
        pl.DataFrame({"k": pl.arange(0, need, dtype=pl.UInt64, eager=True)})
        .with_columns(
            ((pl.col("k") * config.IP_STEP) % config.IP_SPAN + config.IP_BASE)
            .cast(pl.Int64)
            .alias("ip_int")
        )
        .join(pl.DataFrame({"ip_int": taken.unique()}), on="ip_int", how="anti")
        .sort("k")
        .head(ids.len())
    )
    return pl.DataFrame(
        {"ip_id": ids, "ip_int": candidates.get_column("ip_int")}
    ).with_columns(to_dotted(pl.col("ip_int")).alias("ip"))
