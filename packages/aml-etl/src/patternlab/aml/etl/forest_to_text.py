import re


def tree_to_compact(forest):
    relations = []
    roots = [root for root, _ in forest]

    def walk(parent, children):
        if not children:
            return

        parts = []

        for child, minutes, amount, reverse_amount, grandchildren in children:
            parts.append(f"{child}[{minutes},{amount},{reverse_amount}]")
            walk(child, grandchildren)

        relations.append(f"{parent}:{','.join(parts)}")

    for root, children in forest:
        walk(root, children)

    return f"ROOTS={','.join(roots)};" + ";".join(relations)


def compact_to_tree(s):
    if not s or not str(s).strip():
        return []

    relations = s.split(";")

    root_part = relations.pop(0)
    if not root_part.startswith("ROOTS="):
        raise ValueError("Missing ROOTS section")

    roots = root_part.removeprefix("ROOTS=").split(",")
    nodes = {}

    for relation in relations:
        relation = relation.strip()

        if ":" not in relation:
            continue

        parent, children_str = relation.split(":", 1)
        children = []

        for match in re.finditer(
            r"([^,\[\s]+)\[([^,\]]+),([^,\]]+),([^,\]]+)\]",
            children_str,
        ):
            children.append(
                (
                    match.group(1),
                    int(match.group(2)),
                    float(match.group(3)),
                    float(match.group(4)),
                    [],
                )
            )

        nodes[parent] = children

    def build(node, path=None):
        path = set() if path is None else path

        if node in path:
            return []  # Prevent infinite recursion from cycles

        next_path = path | {node}

        return [
            (
                child,
                minutes,
                amount,
                reverse_amount,
                build(child, next_path),
            )
            for child, minutes, amount, reverse_amount, _ in nodes.get(node, [])
        ]

    return [(root, build(root)) for root in roots]


def forest_to_text(forest):
    """Nested forest -> nicely formatted forest."""

    lines = []

    def walk(children, prefix=""):
        for i, (node, minutes, amount, reverse_amount, grandchildren) in enumerate(
            children
        ):
            last = i == len(children) - 1

            connector = "└── " if last else "├── "
            lines.append(
                f"{prefix}{connector}{node} [{minutes},{amount},{reverse_amount}]"
            )

            if grandchildren:
                extension = "    " if last else "│   "
                walk(grandchildren, prefix + extension)

    for root, children in forest:
        lines.append(root)
        walk(children)

    return "\n".join(lines)


forest = [
    [
        "C1130",
        [
            [
                "C8461",
                0,
                11025.17,
                0.0,
                [
                    [
                        "M907",
                        26402,
                        2928.31,
                        0.0,
                        [
                            ["C9043", 5750, 0.0, 4884.43, []],
                            ["C3619", 5380, 0.0, 2206.88, []],
                            ["C8566", 1153, 0.0, 2314.88, []],
                            ["C4780", 1074, 0.0, 2794.49, []],
                            ["C5273", 1802, 0.0, 2252.65, []],
                        ],
                    ],
                    [
                        "M439",
                        30809,
                        3197.77,
                        0.0,
                        [
                            ["C7109", 8243, 0.0, 2603.52, []],
                            ["C8605", 5016, 0.0, 3174.97, []],
                            ["C4252", 2029, 0.0, 2412.64, []],
                            ["C7796", 136, 0.0, 5739.94, []],
                            ["C72", 9554, 0.0, 2908.62, []],
                        ],
                    ],
                ],
            ],
            [
                "C9034",
                16765,
                15865.43,
                0.0,
                [
                    [
                        "M397",
                        8380,
                        3616.97,
                        0.0,
                        [
                            ["C5644", 3697, 0.0, 3620.83, []],
                            ["C7819", 2763, 0.0, 3146.84, []],
                            ["C3823", 3360, 0.0, 3869.21, []],
                            ["C8795", 5210, 0.0, 2649.88, []],
                            ["C6005", 9087, 0.0, 6188.45, []],
                        ],
                    ],
                    [
                        "M564",
                        23943,
                        2691.46,
                        0.0,
                        [
                            ["C8663", 20208, 0.0, 2775.93, []],
                            ["C8353", 15411, 0.0, 2536.43, []],
                            ["C4080", 14572, 0.0, 3542.5, []],
                            ["C6255", 11843, 0.0, 2491.49, []],
                            ["C155", 6104, 0.0, 3166.43, []],
                        ],
                    ],
                ],
            ],
        ],
    ],
    [
        "C8461",
        [
            [
                "C1130",
                0,
                0.0,
                11025.17,
                [
                    [
                        "C9034",
                        16765,
                        15865.43,
                        0.0,
                        [
                            ["M397", 8380, 3616.97, 0.0, []],
                            ["M564", 23943, 2691.46, 0.0, []],
                        ],
                    ]
                ],
            ],
            [
                "M907",
                26402,
                2928.31,
                0.0,
                [
                    [
                        "C9043",
                        5750,
                        0.0,
                        4884.43,
                        [
                            ["M854", 6436, 2697.77, 0.0, []],
                            ["M607", 18841, 3733.2, 0.0, []],
                        ],
                    ],
                    ["C3619", 5380, 0.0, 2206.88, [["M322", 4093, 6163.05, 0.0, []]]],
                    [
                        "C8566",
                        1153,
                        0.0,
                        2314.88,
                        [
                            ["M192", 49, 2603.19, 0.0, []],
                            ["M528", 11884, 2616.5, 0.0, []],
                        ],
                    ],
                    ["C4780", 1074, 0.0, 2794.49, []],
                    [
                        "C5273",
                        1802,
                        0.0,
                        2252.65,
                        [
                            ["M581", 451, 2423.52, 0.0, []],
                            ["M477", 11690, 2309.21, 0.0, []],
                            ["M766", 12496, 4260.46, 0.0, []],
                        ],
                    ],
                ],
            ],
            [
                "M439",
                30809,
                3197.77,
                0.0,
                [
                    [
                        "C7109",
                        8243,
                        0.0,
                        2603.52,
                        [
                            ["M998", 2236, 3543.96, 0.0, []],
                            ["M368", 1659, 2720.19, 0.0, []],
                            ["M604", 1901, 2899.14, 0.0, []],
                            ["M27", 2679, 2486.19, 0.0, []],
                            ["M76", 6527, 2620.33, 0.0, []],
                        ],
                    ],
                    ["C8605", 5016, 0.0, 3174.97, []],
                    ["C4252", 2029, 0.0, 2412.64, [["M374", 2486, 3975.42, 0.0, []]]],
                    [
                        "C7796",
                        136,
                        0.0,
                        5739.94,
                        [
                            ["M779", 5775, 2986.7, 0.0, []],
                            ["M156", 3425, 3863.56, 0.0, []],
                        ],
                    ],
                    ["C72", 9554, 0.0, 2908.62, [["M562", 11265, 3863.4, 0.0, []]]],
                ],
            ],
        ],
    ],
]


if __name__ == "__main__":

    # Forest -> compact
    s = tree_to_compact(forest)

#    print("COMPACT:")
#    print(s)

    print("\n" + "=" * 50 + "\n")

    # Compact -> forest
    forest2 = compact_to_tree(s)

    print("TREE:")
    print(forest_to_text(forest2))
