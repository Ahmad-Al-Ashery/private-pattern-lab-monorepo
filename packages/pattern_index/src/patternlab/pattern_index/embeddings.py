"""Step 3: embed ``text`` with unit-length vectors, cached in ``embeddings.parquet``.

The cache holds ``uid``, ``text_hash`` and ``vector``, with the model name in the
file's metadata. On each run only rows that are new or whose text changed are
embedded; everything else is reused. A different model than the one in the
cache is refused unless ``re_embed=True``, so nothing is re-embedded by accident.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger(__name__)

_MODEL_KEY = b"embedding_model"


class EmbeddingCacheMismatch(RuntimeError):
    """The cache was built with another model."""


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def embed_texts(
    texts: list[str],
    model_name: str,
    batch_size: int = 64,
    device: str | None = None,
) -> np.ndarray:
    """Encode texts with sentence-transformers; returns float32 unit vectors."""
    from sentence_transformers import SentenceTransformer  # [embed] extra

    model = SentenceTransformer(model_name, device=device)
    vectors = model.encode(
        texts,
        batch_size=batch_size,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=True,
    )
    return vectors.astype(np.float32)


def vectors_to_arrow(vectors: np.ndarray) -> pa.FixedSizeListArray:
    vectors = np.ascontiguousarray(vectors, dtype=np.float32)
    return pa.FixedSizeListArray.from_arrays(pa.array(vectors.ravel()), vectors.shape[1])


def read_cache(path: Path) -> tuple[str | None, dict[str, tuple[str, np.ndarray]]]:
    """Return (model name, {uid: (text_hash, vector)}) or (None, {}) if there is no cache."""
    if not path.is_file():
        return None, {}
    table = pq.read_table(path)
    meta = table.schema.metadata or {}
    model = meta.get(_MODEL_KEY, b"").decode() or None
    uids = table.column("uid").to_pylist()
    hashes = table.column("text_hash").to_pylist()
    vectors = np.asarray(table.column("vector").to_pylist(), dtype=np.float32)
    return model, {u: (h, v) for u, h, v in zip(uids, hashes, vectors)}


def write_cache(path: Path, uids: list[str], hashes: list[str], vectors: np.ndarray, model: str) -> None:
    table = pa.table(
        {
            "uid": pa.array(uids, pa.string()),
            "text_hash": pa.array(hashes, pa.string()),
            "vector": vectors_to_arrow(vectors),
        }
    )
    table = table.replace_schema_metadata({_MODEL_KEY: model.encode()})
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def load_or_embed(
    df: pd.DataFrame,
    cache_path: str | Path,
    model_name: str,
    re_embed: bool = False,
    batch_size: int = 64,
    device: str | None = None,
) -> np.ndarray:
    """Vectors for ``df`` (same row order), reusing ``cache_path`` where possible."""
    cache_path = Path(cache_path)
    cached_model, cache = read_cache(cache_path)
    if cached_model and cached_model != model_name and not re_embed:
        raise EmbeddingCacheMismatch(
            f"{cache_path} was built with {cached_model!r} but the model is now {model_name!r}. "
            "Set EMBEDDING_MODEL back, or pass --re-embed to rebuild the cache."
        )
    if re_embed:
        cache = {}

    uids = df["uid"].tolist()
    texts = df["text"].tolist()
    hashes = [text_hash(t) for t in texts]
    todo = [i for i, (u, h) in enumerate(zip(uids, hashes)) if cache.get(u, ("",))[0] != h]
    log.info(
        "Embeddings: %d reused from cache, %d to embed with %s",
        len(uids) - len(todo),
        len(todo),
        model_name,
    )

    fresh: dict[int, np.ndarray] = {}
    if todo:
        new_vectors = embed_texts([texts[i] for i in todo], model_name, batch_size, device)
        fresh = dict(zip(todo, new_vectors))

    vectors = np.stack([fresh[i] if i in fresh else cache[u][1] for i, u in enumerate(uids)])
    if todo or len(cache) != len(uids):
        write_cache(cache_path, uids, hashes, vectors, model_name)
    return vectors
