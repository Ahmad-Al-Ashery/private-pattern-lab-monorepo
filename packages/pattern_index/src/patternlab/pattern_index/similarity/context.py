"""Running a circuit: candidate pairs, shared state, score memo and the on-disk pair cache.

    ctx = PairContext.build(df, vectors, floor=0.80, defaults={...}, cache_dir=...)
    log = run_circuit(parse_circuit("cosine & cross_encoder"), ctx)

Candidates are every pair (i < j) with cosine >= ``floor``; cosine is always the
candidate generator (the "loose threshold"), whatever gates the circuit uses.
Scores are memoised per ``gate.score_key`` in the context, so running several
circuits on one context (``compare``) scores each pair once per model. Model
gates also keep their scores in ``cache_dir`` keyed by text hashes, so re-runs
skip the model entirely for pairs it has already seen.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from patternlab.pattern_index.embeddings import text_hash
from patternlab.pattern_index.similarity.base import Node
from patternlab.pattern_index.similarity.relations import pair_relation

if TYPE_CHECKING:
    from patternlab.pattern_index.similarity.base import Gate

log = logging.getLogger(__name__)

DUP = "dup"
NOT_DUP = "not_dup"


# --------------------------------------------------------------------------- disk cache


class PairCache:
    """Directional pair scores on disk: one parquet per (score name, model), keyed by text hashes."""

    def __init__(self, cache_dir: str | Path | None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._loaded: dict[tuple[str, str], dict[tuple[str, str], float]] = {}

    def _path(self, name: str, model: str) -> Path:
        assert self.cache_dir is not None
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", model)
        return self.cache_dir / f"{name}__{slug}.parquet"

    def _table(self, name: str, model: str) -> dict[tuple[str, str], float]:
        key = (name, model)
        if key not in self._loaded:
            table: dict[tuple[str, str], float] = {}
            if self.cache_dir and self._path(name, model).is_file():
                t = pq.read_table(self._path(name, model))
                table = dict(
                    zip(
                        zip(t.column("a").to_pylist(), t.column("b").to_pylist()),
                        t.column("value").to_pylist(),
                    )
                )
            self._loaded[key] = table
        return self._loaded[key]

    def get_or_compute(
        self,
        name: str,
        model: str,
        keys: list[tuple[str, str]],
        compute: Callable[[list[int]], np.ndarray],
    ) -> np.ndarray:
        """Values for ``keys``; ``compute(positions)`` is called only for the missing ones."""
        table = self._table(name, model)
        missing = [k for k, key in enumerate(keys) if key not in table]
        # The same key can appear twice (identical texts); compute it once.
        first: dict[tuple[str, str], int] = {}
        todo = [k for k in missing if first.setdefault(keys[k], k) == k]
        log.info(
            "%s (%s): %d pairs, %d from cache, %d to score",
            name, model, len(keys), len(keys) - len(missing), len(todo),
        )
        if todo:
            values = np.asarray(compute(todo), dtype=float)
            for k, v in zip(todo, values):
                table[keys[k]] = float(v)
            self._save(name, model, table)
        return np.array([table[key] for key in keys], dtype=float)

    def _save(self, name: str, model: str, table: dict[tuple[str, str], float]) -> None:
        if not self.cache_dir:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        keys = list(table)
        pq.write_table(
            pa.table(
                {
                    "a": pa.array([k[0] for k in keys], pa.string()),
                    "b": pa.array([k[1] for k in keys], pa.string()),
                    "value": pa.array(list(table.values()), pa.float64()),
                }
            ),
            self._path(name, model),
        )


# --------------------------------------------------------------------------- context


def candidate_pairs(df: pd.DataFrame, sims: np.ndarray, floor: float) -> pd.DataFrame:
    """Every pair i < j with cosine >= ``floor``: ``_i, _j, cosine, relation``."""
    i, j = np.nonzero(np.triu(sims >= floor, k=1))
    return pd.DataFrame(
        {
            "_i": i,
            "_j": j,
            "cosine": sims[i, j].astype(float),
            "relation": pair_relation(df, i, j),
        }
    )


@dataclass
class PairContext:
    df: pd.DataFrame
    vectors: np.ndarray
    sims: np.ndarray
    pairs: pd.DataFrame
    floor: float
    defaults: dict[str, Any] = field(default_factory=dict)
    device: str | None = None
    batch_size: int = 32
    cache: PairCache = field(default_factory=lambda: PairCache(None))
    _memo: dict[tuple[Hashable, str], np.ndarray] = field(default_factory=dict, repr=False)
    _shared: dict[Hashable, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def build(
        cls,
        df: pd.DataFrame,
        vectors: np.ndarray,
        floor: float,
        defaults: dict[str, Any] | None = None,
        cache_dir: str | Path | None = None,
        device: str | None = None,
        batch_size: int = 32,
    ) -> PairContext:
        df = df.reset_index(drop=True)
        sims = vectors @ vectors.T
        pairs = candidate_pairs(df, sims, floor)
        log.info(
            "Candidates (cosine >= %.2f): %d pairs (%d parent/child or sibling)",
            floor, len(pairs), int((pairs["relation"] != "").sum()),
        )
        return cls(
            df=df,
            vectors=vectors,
            sims=sims,
            pairs=pairs,
            floor=floor,
            defaults=dict(defaults or {}),
            device=device,
            batch_size=batch_size,
            cache=PairCache(cache_dir),
        )

    # ------------------------------------------------------------------ shared data

    @cached_property
    def texts(self) -> np.ndarray:
        return self.df["text"].fillna("").astype(str).to_numpy()

    @cached_property
    def hashes(self) -> np.ndarray:
        return np.array([text_hash(t) for t in self.texts], dtype=object)

    def ij(self, rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return self.pairs["_i"].to_numpy()[rows], self.pairs["_j"].to_numpy()[rows]

    def shared(self, key: Hashable, factory: Callable[[], Any]) -> Any:
        """Build once per context (models, rank matrices, ...)."""
        if key not in self._shared:
            self._shared[key] = factory()
        return self._shared[key]

    def directional_scores(
        self,
        name: str,
        model: str,
        a: np.ndarray,
        b: np.ndarray,
        compute: Callable[[list[str], list[str]], np.ndarray],
    ) -> np.ndarray:
        """Score text[a[k]] -> text[b[k]] for every k through the disk cache."""
        keys = list(zip(self.hashes[a], self.hashes[b]))

        def run(positions: list[int]) -> np.ndarray:
            return compute(
                [self.texts[a[p]] for p in positions], [self.texts[b[p]] for p in positions]
            )

        return self.cache.get_or_compute(name, model, keys, run)

    # ------------------------------------------------------------------ memo

    def scores_for(self, gate: Gate, rows: np.ndarray) -> dict[str, np.ndarray]:
        """``gate``'s scores for ``rows``, scoring only rows it has not scored yet."""
        key = gate.score_key(self)
        arrays = {
            c: self._memo.setdefault((key, c), np.full(len(self.pairs), np.nan))
            for c in gate.columns
        }
        todo = rows[np.isnan(arrays[gate.columns[0]][rows])]
        if todo.size:
            fresh = gate.score(self, todo)
            for c in gate.columns:
                arrays[c][todo] = np.asarray(fresh[c], dtype=float)
        return {c: arrays[c][rows] for c in gate.columns}

    def score_table(self, circuit: Node) -> pd.DataFrame:
        """One column per score the circuit's gates produced (NaN where a gate never ran).

        Two gates writing the same column name (e.g. two cross-encoder models)
        get ``_2``, ``_3`` suffixes.
        """
        out: dict[str, np.ndarray] = {}
        seen: set[tuple[Hashable, str]] = set()
        for gate in circuit.leaves():
            key = gate.score_key(self)
            for c in gate.columns:
                if (key, c) in seen:
                    continue
                seen.add((key, c))
                name, n = c, 1
                while name in out:
                    n += 1
                    name = f"{c}_{n}"
                out[name] = self._memo.get((key, c), np.full(len(self.pairs), np.nan))
        return pd.DataFrame(out, index=self.pairs.index)


# --------------------------------------------------------------------------- run


def run_circuit(circuit: Node, ctx: PairContext) -> pd.DataFrame:
    """The dedupe log for one circuit, highest cosine first.

    Columns: ``uid_a, uid_b, relation, cosine, <gate scores...>, decision, _i, _j``.
    """
    rows = np.arange(len(ctx.pairs))
    passed = circuit.evaluate(ctx, rows) if rows.size else np.zeros(0, bool)
    uids = ctx.df["uid"].to_numpy()
    scores = ctx.score_table(circuit).drop(columns="cosine", errors="ignore")
    out = pd.concat(
        [
            pd.DataFrame(
                {
                    "uid_a": uids[ctx.pairs["_i"].to_numpy()],
                    "uid_b": uids[ctx.pairs["_j"].to_numpy()],
                    "relation": ctx.pairs["relation"],
                    "cosine": ctx.pairs["cosine"].round(4),
                }
            ),
            scores.round(4),
            pd.DataFrame(
                {
                    "decision": np.where(passed, DUP, NOT_DUP),
                    "_i": ctx.pairs["_i"],
                    "_j": ctx.pairs["_j"],
                }
            ),
        ],
        axis=1,
    )
    out = out.sort_values("cosine", ascending=False, kind="stable").reset_index(drop=True)
    log.info(
        "Circuit %s: %d of %d candidate pairs are duplicates", circuit, int(passed.sum()), len(out)
    )
    return out
