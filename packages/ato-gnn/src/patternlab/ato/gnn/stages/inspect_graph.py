"""Step 5 (debug aid): build one graph exactly as training sees it, print it and optionally plot it."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import polars as pl

from ..config import CONTEXT_DIR, EDGE_TYPES, INSPECT_DIR, SEED
from ..graph import ENTITY_FEATURES, GraphStore
from ..store import lookup_vocab
from ..utils import setup_logging

log = logging.getLogger(__name__)

DECODED = ("user", "ip", "asn", "country", "ua", "device")


def _pick(store: GraphStore, args) -> int:
    if args.target is not None:
        return args.target
    t = store.targets
    if args.row_id is not None:
        hit = t.filter(pl.col("row_id") == args.row_id)
        if hit.is_empty():
            raise SystemExit(f"row_id {args.row_id} is not a sampled target")
        return int(hit["target"][0])
    if args.fold is not None:
        t = t.filter(pl.col("fold") == args.fold)
    if args.pick != "random":
        t = t.filter(pl.col("label") == int(args.pick == "positive"))
    if args.require_neighbors:
        t = t.filter(pl.col("n_other_sessions") > 0)
    if t.is_empty():
        raise SystemExit("no target matches the selection")
    return int(t["target"][int(np.random.default_rng(args.seed).integers(t.height))])


def _session_table(store: GraphStore, target: int, context_dir: Path) -> pl.DataFrame:
    s = store.sessions_of(target)
    frame = pl.read_parquet(context_dir / "sessions.parquet").select(pl.all().gather(s))
    frame = frame.with_columns(
        pl.Series("node", np.arange(len(s))),
        pl.from_epoch("ts_ms", time_unit="ms").alias("time"),
    )
    store_dir = Path(store.meta["store"])
    for name in DECODED:
        vocab = lookup_vocab(name, frame[name].to_numpy(), store_dir).rename({"code": name, "value": f"{name}_value"})
        frame = frame.join(vocab, on=name, how="left", maintain_order="left")
    return frame.select(
        "node", "time", "user_value", "ato", "success", "attack_ip", "rtt",
        "ip_value", "asn_value", "country_value", "device_value", "ua_value",
    )


def _plot(data, path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import networkx as nx

    g = nx.Graph()
    for node_type in data.node_types:
        for i in range(data[node_type].num_nodes):
            g.add_node((node_type, i), kind=node_type)
    for src, rel, dst in EDGE_TYPES:
        for a, b in data[src, rel, dst].edge_index.t().tolist():
            g.add_edge((src, a), (dst, b))
    kinds = sorted({k for _, k in g.nodes(data="kind")})
    cmap = plt.get_cmap("tab20")
    colors = [cmap(kinds.index(k) % 20) for _, k in g.nodes(data="kind")]
    target = ("session", int(data["session"].target_mask.nonzero()[0, 0]))
    sizes = [260 if n == target else 60 for n in g.nodes]
    fig, ax = plt.subplots(figsize=(14, 11))
    nx.draw_networkx(g, nx.spring_layout(g, seed=0), ax=ax, node_color=colors, node_size=sizes, with_labels=False, width=0.4)
    for i, k in enumerate(kinds):
        ax.scatter([], [], color=cmap(i % 20), label=k)
    ax.legend(loc="upper left")
    ax.set_title(f"graph of target {int(data.target_id)} (label={int(data.y)}), large dot = analysed login")
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--context", type=Path, default=CONTEXT_DIR)
    p.add_argument("--target", type=int, help="target index (row of targets.parquet)")
    p.add_argument("--row-id", type=int, help="original CSV index of a sampled login")
    p.add_argument("--fold", type=int, help="pick from this CV fold only")
    p.add_argument("--pick", choices=("positive", "negative", "random"), default="positive")
    p.add_argument("--require-neighbors", action="store_true", help="only graphs that contain other accounts")
    p.add_argument("--plot", action="store_true", help="save a PNG of the graph (needs networkx + matplotlib)")
    p.add_argument("--out", type=Path, default=INSPECT_DIR)
    p.add_argument("--seed", type=int, default=SEED)
    args = p.parse_args(argv)
    setup_logging()

    store = GraphStore(args.context)
    target = _pick(store, args)
    data = store.build(target)

    pl.Config.set_tbl_rows(60)
    pl.Config.set_tbl_cols(20)
    pl.Config.set_fmt_str_lengths(40)
    log.info("target:\n%s", store.targets.filter(pl.col("target") == target))
    log.info("graph:\n%s", data)
    log.info("sessions (node 0 = analysed login):\n%s", _session_table(store, target, args.context))
    log.info("account features %s:\n%s", data["account"].x.shape, data["account"].x[:10])
    for node_type in ("ip", "country", "ua"):
        log.info("%s node features:\n%s", node_type,
                 pl.DataFrame(data[node_type].x[:10].numpy(), schema=list(ENTITY_FEATURES)))
    tab = dict(zip(store.feature_names, store.tab[target]))
    log.info("tabular features (standardised), Freeman part:\n%s",
             "\n".join(f"  {n:28s} {v:+.3f}" for n, v in tab.items() if n.endswith(("_seen", "_freeman")) or n == "freeman_score"))

    if args.plot:
        args.out.mkdir(parents=True, exist_ok=True)
        path = args.out / f"graph_{target}.png"
        _plot(data, path)
        log.info("plot written to %s", path)


if __name__ == "__main__":
    main()
