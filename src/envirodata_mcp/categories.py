"""The static root-category list (design §2.4 "Static schemas", §9.1 search_layers).

Category enums are static in code; they are only *validated* against the catalog's root
groups when the catalog loads (``category_mismatch``).
"""

from __future__ import annotations

from collections.abc import Iterable

CATEGORIES: tuple[str, ...] = (
    "Environmental Quality",
    "Ecosystem Conservation and Restoration",
    "Wetlands, Forests, and Ecosystems",
    "Community Health",
    "Energy Development",
    "Reference",
)


def category_mismatch(root_names: Iterable[str | None]) -> list[str]:
    """Warnings for root groups missing from, or unknown to, the static category list."""
    names = [n for n in root_names if n]
    unknown = [n for n in names if n not in CATEGORIES]
    missing = [c for c in CATEGORIES if c not in names]
    out: list[str] = []
    if unknown:
        out.append(
            "the site's root categories include ones this server does not know ("
            + "; ".join(unknown[:6]) + "); category filters cannot select them"
        )
    if missing:
        out.append(
            "categories not found among the site's root groups ("
            + "; ".join(missing) + "); category filters for them match no layers"
        )
    return out
