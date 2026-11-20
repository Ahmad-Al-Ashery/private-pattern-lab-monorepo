"""Markdown summary tables."""

from __future__ import annotations

from pathlib import Path

COLUMNS = (
    "pr_auc",
    "roc_auc",
    "best_f1",
    "recall@0.1%",
    "precision@0.1%",
    "recall@1%",
    "precision@1%",
    "precision@val_thr",
    "recall@val_thr",
    "f1@val_thr",
)


def table(rows: dict[str, dict], columns=COLUMNS) -> str:
    head = "| model | " + " | ".join(columns) + " |"
    sep = "|---|" + "---|" * len(columns)
    lines = [head, sep]
    for name, m in rows.items():
        cells = []
        for c in columns:
            v = m.get(c)
            cells.append("" if v is None else f"{v:.4f}" if isinstance(v, float) else str(v))
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def write(path: Path, title: str, sections: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = [f"# {title}", ""]
    for heading, text in sections:
        body += [f"## {heading}", "", text, ""]
    path.write_text("\n".join(body))
