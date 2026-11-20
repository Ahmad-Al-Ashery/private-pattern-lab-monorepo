"""Grouping of the analysed login's tabular features into feature tokens.

The preprocessing package produces ~110 per-login features (Freeman statistics per entity type, account
behaviour, previous-login changes, paper features, graph aggregates). Each group below becomes one
graph token, so the LLM sees a handful of semantically coherent tokens instead of one flat vector.
"""

from __future__ import annotations

FEATURE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("account", ("acc_", "freeman_score")),
    ("previous_login", ("prev_",)),
    ("login", ("login_",)),
    ("graph", ("graph_",)),
    ("network", ("ip_", "asn_", "country_", "region_", "city_")),
    ("client", ("ua_", "browser_", "os_", "device_")),
)


def feature_groups(names: list[str]) -> list[tuple[str, list[int]]]:
    """(group name, column indices) for every non-empty group; unmatched columns go to "other"."""
    taken: set[int] = set()
    groups = []
    for group, prefixes in FEATURE_GROUPS:
        idx = [i for i, n in enumerate(names) if i not in taken and n.startswith(prefixes)]
        taken.update(idx)
        if idx:
            groups.append((group, idx))
    rest = [i for i in range(len(names)) if i not in taken]
    if rest:
        groups.append(("other", rest))
    return groups
