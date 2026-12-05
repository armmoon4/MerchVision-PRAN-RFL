"""
app/brands.py — Dynamic PRAN Brand Registry & Classification Guardrails.

Provides:
  1. Config-driven PRAN brand portfolio registry including Bisk Club and FMCG lines.
  2. Dynamic auto-extension of registry from itemsdb.csv with strict generic-word filtering.
  3. Comprehensive competitor brand registry preventing false-positive PRAN detections.
  4. BrandClass classification and evidence-based guardrails.
"""
from __future__ import annotations

import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Set

logger = logging.getLogger(__name__)

# Base canonical PRAN portfolio brands, sub-brands, and FMCG product lines
BASE_PRAN_BRANDS: Set[str] = {
    "pran",
    "bisk club",
    "biskclub",
    "mama cube",
    "europa",
    "shero",
    "potata",
    "frooto",
    "drinko",
    "mr. noodles",
    "mr noodles",
    "mr. noodle",
    "mr noodle",
    "pran up",
    "pranup",
    "all time",
    "alltime",
    "jhatpat",
    "jhatpot",
    "wonder bakery",
    "wonder",
    "power",
    "kofi house",
    "aktive",
    "lavilla",
    "lavila",
    "latina",
    "goodlife",
    "cheer up",
    "cheerup",
    "maxx",
    "veve",
    "canton",
    "current",
    "badam vaja",
    "dal vaja",
    "chanachur",
    "pran lassi",
}

# Generic FMCG product category and descriptor words that MUST NOT identify brand on their own
GENERIC_CATEGORY_WORDS: Set[str] = {
    "wafer", "wafers", "biscuit", "biscuits", "cookie", "cookies", "cracker", "crackers",
    "juice", "juices", "drink", "drinks", "water", "tea", "coffee", "beverage", "beverages",
    "chips", "snack", "snacks", "noodle", "noodles", "cake", "cakes", "rusk", "toast",
    "roll", "rolls", "oil", "sauce", "spices", "spice", "salt", "sugar", "flour", "rice",
    "cube", "cubes", "cream", "creams", "milk", "chocolate", "choco", "mango", "orange",
    "apple", "lemon", "strawberry", "pineapple", "pomegranate", "cheese", "vanilla", "butter",
    "peanut", "plain", "spicy", "hot", "sweet", "chilli", "chili", "mustard", "dry", "super",
    "daily", "red", "green", "yellow", "white", "black", "gold", "premium", "classic",
    "family", "party", "cup", "pack", "packet", "jar", "tin", "can", "mini", "jumbo",
    "maxi", "regular", "original", "flavour", "flavor", "flavoured", "flavored", "powder",
    "paste", "pure", "crispy", "special", "instant", "mix", "plus", "extra", "natural",
    "taste", "crunchy", "crisp", "combo", "box", "piece", "pieces", "pcs", "gm", "g", "ml", "kg", "ltr",
    "ghee", "semolina", "suji", "semai", "dal", "lentil", "lentils", "atta", "maida", "besan",
    "pickle", "pickles", "chutney", "jam", "jelly", "vinegar", "vermicelli", "laccha",
    "soybean", "sunflower", "turmeric", "cumin", "coriander", "pepper", "candy", "lollipop",
}

# Major known competitor brands to prevent false-positive PRAN classification
COMPETITOR_BRANDS: Set[str] = {
    # Biscuits, wafers & confectionery
    "julie", "julie's", "julies", "nabati", "jacker", "muzic", "cocopie", "choco pie",
    "chocopie", "oreo", "munchy", "munchy's", "munchys", "hup seng", "hupseng", "roma",
    "olympic", "lexus", "chipsmore", "chips more", "tiger", "kraft", "good day", "goodday",
    "britannia", "parle", "sunfeast", "cadbury", "kitkat", "kit kat", "toblerone",
    # Instant noodles & foods
    "maggi", "knorr", "indomie", "samyang", "nissin", "mama noodles", "mama instant",
    "danish", "fresh", "acme", "aci", "igloo", "bashundhara", "teer", "rupchanda",
    # Dairy & beverages
    "nestle", "danone", "milo", "horlicks", "coca-cola", "coca cola", "coke", "pepsi",
    "sprite", "fanta", "7up", "mirinda", "mountain dew", "sting", "twister", "tropicana",
    "v-soy", "vsoy", "yeo's", "yeos", "pokka", "marigold", "f&n", "ribena", "tang",
    "red bull", "shark", "monster", "heineken", "carlsberg", "tiger beer",
}

_EXTENDED_REGISTRY: Set[str] | None = None
_PRAN_PATTERN: "re.Pattern[str] | None" = None

# Only catalogue-derived tokens containing one of these PRAN brand stems are
# accepted into the registry. Sub-category names in itemsdb.csv are mostly
# generic category labels ("120-Dairy", "Honey", "Shampoo", "Potato") — adding
# those as "brands" made any competitor product mentioning them count as PRAN,
# inflating PRAN share-of-shelf and the Retail Execution Score.
_PRAN_BRAND_STEMS = (
    "pran", "bisk", "b.club", "froot", "drinko", "potata", "shero", "europa", "mama",
)


def _is_valid_dynamic_token(token: str) -> bool:
    return (
        len(token) >= 4
        and not token.isdigit()
        and token not in GENERIC_CATEGORY_WORDS
        and not any(comp in token for comp in COMPETITOR_BRANDS)
        and any(stem in token for stem in _PRAN_BRAND_STEMS)
    )


def _compile_alternation(tokens: Set[str]) -> "re.Pattern[str]":
    """One word-boundary alternation regex (longest tokens first) instead of N separate searches."""
    ordered = sorted(tokens, key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(t) for t in ordered) + r")\b")


_COMPETITOR_PATTERN = _compile_alternation(COMPETITOR_BRANDS)


def build_brand_registry(csv_path: str | None = None) -> Set[str]:
    """
    Builds and caches the PRAN brand token registry: the curated portfolio plus
    brand-like tokens from itemsdb.csv that contain a known PRAN brand stem.
    Generic category descriptors and competitor tokens are never added.
    """
    global _EXTENDED_REGISTRY, _PRAN_PATTERN
    if _EXTENDED_REGISTRY is not None:
        return _EXTENDED_REGISTRY

    registry = {b for b in BASE_PRAN_BRANDS if b not in GENERIC_CATEGORY_WORDS}

    target_path = csv_path or os.getenv("ITEMS_DB_CSV", "itemsdb.csv")
    csv_file = Path(target_path)
    if not csv_file.exists():
        alt_path = Path(__file__).resolve().parent.parent / "itemsdb.csv"
        if alt_path.exists():
            csv_file = alt_path

    if csv_file.exists():
        try:
            import csv
            with open(csv_file, "r", encoding="utf-8-sig", errors="replace") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    # 1. Sub-brands embedded in Sub Category Name (e.g. 015-DRINKO, 060-Frooto)
                    subcat = (row.get("Sub Category Name") or row.get("sub_category_name") or "").strip().lower()
                    for part in re.split(r"[-_/,\s]+", subcat):
                        part_clean = part.strip()
                        if _is_valid_dynamic_token(part_clean):
                            registry.add(part_clean)

                    # 2. Brand prefixes of Item Name (first word / first two words)
                    name = (row.get("Item Name") or row.get("item_name") or "").strip().lower()
                    words = [w.strip("-,.()") for w in re.split(r"\s+", name) if w.strip("-,.()")]
                    if words and _is_valid_dynamic_token(words[0]):
                        registry.add(words[0])
                    if len(words) >= 2:
                        first_two = f"{words[0]} {words[1]}"
                        if (
                            not any(w in GENERIC_CATEGORY_WORDS for w in words[:2])
                            and not any(comp in first_two for comp in COMPETITOR_BRANDS)
                            and any(b in first_two for b in ("bisk club", "mama cube", "mr noodle", "pran up", "all time"))
                        ):
                            registry.add(first_two)

            logger.info("Brand registry initialized with %d PRAN brand tokens from %s", len(registry), csv_file)
        except Exception as e:
            logger.warning("Could not auto-extend brand registry from CSV (%s): %s", csv_file, e)

    _PRAN_PATTERN = _compile_alternation({t for t in registry if len(t) >= 3})
    _EXTENDED_REGISTRY = registry
    return _EXTENDED_REGISTRY


@lru_cache(maxsize=4096)
def is_competitor_brand(text: str) -> bool:
    """Return True if text explicitly matches or contains any known competitor brand."""
    if not text:
        return False
    return _COMPETITOR_PATTERN.search(text.strip().lower()) is not None


@lru_cache(maxsize=4096)
def is_known_pran_token(text: str) -> bool:
    """Check if the provided text matches or contains any known PRAN brand token."""
    if not text:
        return False
    norm = text.strip().lower()

    # If explicit competitor brand is in the name, it is NOT PRAN
    if is_competitor_brand(norm):
        return False

    reg = build_brand_registry()
    if norm in reg:
        return True
    return _PRAN_PATTERN is not None and _PRAN_PATTERN.search(norm) is not None
