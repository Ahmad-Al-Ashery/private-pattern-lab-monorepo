"""Pattern index: load fraud-pattern sources, embed, dedupe, draft categories, store in LanceDB.

Modules:
    sources     where the 12 input files come from; fetch_sources()
    loaders     one loader per source -> common columns; load_all()
    validate    Step 2 checks on the merged frame
    embeddings  unit-length embeddings with an incremental parquet cache
    similarity  pluggable pair gates (cosine, mutual_knn, cross_encoder, nli) wired into an
                & / | circuit; Leiden grouping and medoids
    dedupe      duplicate groups from a circuit's pairs, band sampling, threshold tuning
    categorize  place rows into the v3 Category by a leave-one-out kNN vote; review queue
    cluster     unlabeled clustering (UMAP -> HDBSCAN, agglomerative)
    store       LanceDB table and patterns.parquet export
    pipeline    CatalogConfig and the stage functions apps call
"""
