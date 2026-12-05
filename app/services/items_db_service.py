"""
app/services/items_db_service.py — PRAN-RFL Items Catalogue Hybrid Search Service.

Architecture:
  itemsdb.csv  (1,954 products)
      |
      |  on first startup (or force rebuild)
      v
  SentenceTransformer model: all-MiniLM-L6-v2  (384-dim embeddings)
      |
      v
  embeddings/product_embeddings.npy   -- float32 matrix (N x 384), L2-normalised
  embeddings/products_meta.json       -- catalogue metadata list

  At search time (per detected product):
    ┌─────────────────────────────────────────────────────────────────────┐
    │ Step 1 │ Sub-Category filter + Brand filter                         │
    │        │ → search only inside same sub-cat (Lassi) + PRAN products  │
    │        │ → Hybrid score: BM25 + FAISS cosine                        │
    │        │ → If ≥3 results  ──►  proceed to Reranker                  │
    ├────────┼─────────────────────────────────────────────────────────────┤
    │ Step 2 │ Brand-only filter (all sub-categories)                      │
    │        │ → merge with Step 1, deduplicate                            │
    │        │ → If ≥3 results  ──►  proceed to Reranker                  │
    ├────────┼─────────────────────────────────────────────────────────────┤
    │ Step 3 │ Global semantic fallback (original behaviour)               │
    ├────────┴─────────────────────────────────────────────────────────────┤
    │  Reranker: Cross-Encoder  ms-marco-MiniLM-L-6-v2                    │
    │  Final Top-K returned                                                │
    └──────────────────────────────────────────────────────────────────────┘

Public API (drop-in replacement, same signatures):
  load_items_db(force=False)         -> int
  search_item_with_scores(name, top_k=5) -> List[Tuple[float, CatalogueRow]]  (confidence 0.0-1.0)
  search_item(product_name, top_k=5) -> List[CatalogueRow]
  search_catalogue(query, limit=20)  -> List[Dict] (includes 'confidence')
  enrich_product(product_name, top_k=5) -> List[Tuple[float, CatalogueRow]]
  enrich_products(products)          -> List[Dict] (each suggestion includes 'confidence')
  get_catalogue_stats()              -> Dict
  rebuild_embeddings()               -> int   (force rebuild after CSV update)

CSV columns expected:
    Sub Category Name, Sub Category Code, Category Name, Category Code,
    Item Name, Item Code, Item Image URL

Environment variables:
  ITEMS_DB_CSV                      -- override CSV path
  EMBEDDING_MODEL                   -- HuggingFace model name (default: all-MiniLM-L6-v2)
  RERANKER_MODEL                    -- Cross-Encoder model (default: cross-encoder/ms-marco-MiniLM-L-6-v2)
  CATALOGUE_SIMILARITY_THRESHOLD    -- float 0-1, default 0.25
  BM25_WEIGHT                       -- float 0-1, weight for BM25 in hybrid (default: 0.35)
  FAISS_WEIGHT                      -- float 0-1, weight for FAISS in hybrid (default: 0.65)
  ENABLE_RERANKER                   -- "true"/"false", default "true"
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from functools import lru_cache
from app.brands import BASE_PRAN_BRANDS, build_brand_registry, is_competitor_brand, is_known_pran_token

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

CatalogueRow = Dict[str, str]   # one CSV row; keys are CSV column headers

# ---------------------------------------------------------------------------
# Singleton state
# ---------------------------------------------------------------------------

_catalogue: List[CatalogueRow] = []         # all rows from CSV (full metadata)
_embeddings: Optional[np.ndarray] = None    # shape (N, 384) float32, L2-normalised
_model = None                               # SentenceTransformer singleton
_reranker = None                            # CrossEncoder singleton (lazy)
_bm25 = None                               # BM25Okapi index over all product names
_bm25_corpus: List[List[str]] = []         # tokenised corpus (parallel to _catalogue)
_catalogue_tokens: List[Set[str]] = []     # precomputed token sets for fast overlap
_catalogue_clean_names: List[str] = []     # precomputed lowercase item names
_catalogue_flavors: List[Set[frozenset]] = []  # precomputed flavor groups per row
_catalogue_formats: List[Set[frozenset]] = []  # precomputed format groups per row
_loaded: bool = False                       # True once load_items_db() has completed
_load_lock = threading.RLock()              # guards (re)loading of the shared indexes

# Vectorised per-row features (parallel to _catalogue) used by _hybrid_search_indices
_token_rows: Dict[str, np.ndarray] = {}     # token -> row indices containing it
_flavor_mask: np.ndarray = np.zeros(0, dtype=np.int64)  # bitmask over FLAVOR_GROUPS
_format_mask: np.ndarray = np.zeros(0, dtype=np.int64)  # bitmask over FORMAT_GROUPS
_brand_mask_cache: Dict[frozenset, np.ndarray] = {}     # brand tokens -> bool mask over rows
_bm25_postings: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}  # term -> (doc idx, term freq)
_bm25_denom: Optional[np.ndarray] = None    # k1 * (1 - b + b * doc_len / avgdl) per doc

# Semantic flavor groups for FMCG product variant conflict detection
FLAVOR_GROUPS: List[Set[str]] = [
    {"chocolate", "choco", "cocoa"},
    {"strawberry", "s.berry", "sberry", "straw"},
    {"orange"},
    {"pineapple", "p.apple", "papple"},
    {"mango"},
    {"vanilla", "vanila", "milk vanilla"},
    {"milk"},
    {"cheese"},
    {"peanut"},
    {"butter"},
    {"spicy", "chilli", "chili", "hot"},
    {"chicken", "ayam"},
    {"curry", "kari"},
    {"masala"},
    {"lemon", "lime"},
    {"litchi", "lychee"},
    {"coconut"},
    {"blueberry"},
]

# Physical product format groups for structural FMCG conflict detection
FORMAT_GROUPS: List[Set[str]] = [
    {"wafer", "wafers"},
    {"biscuit", "biscuits", "cookie", "cookies", "cracker", "crackers"},
    {"cake", "cakes"},
    {"rusk", "toast"},
    {"noodle", "noodles"},
    {"juice", "drink", "lassi"},
    {"chips", "crackers"},
    {"oil"},
    {"sauce", "ketchup"},
    {"ghee", "butter"},
]

STOP_TOKENS: Set[str] = {
    "pcs", "pack", "packet", "combo", "box", "and", "with", "in", "the", "of", "for", "by",
    "at", "x", "gm", "g", "ml", "kg", "ltr", "size", "flavour", "flavor", "flavoured", "flavored"
}

# Index: sub_category_code -> list of row indices into _catalogue / _embeddings
_subcat_index: Dict[str, List[int]] = {}
# Index: category_code -> list of row indices
_cat_index: Dict[str, List[int]] = {}

# ---------------------------------------------------------------------------
# Configuration (overridable via env vars)
# ---------------------------------------------------------------------------

# Cosine similarity threshold for candidate retrieval in hybrid search
SIMILARITY_THRESHOLD: float = float(
    os.getenv("CATALOGUE_SIMILARITY_THRESHOLD", "0.25")
)

DEFAULT_TOP_K: int = 5

# Sentence Transformer model. all-MiniLM-L6-v2 is ~22 MB and runs on CPU.
EMBEDDING_MODEL: str = os.getenv("EMBEDDING_MODEL", "all-MiniLM-L6-v2")

# Cross-Encoder reranker model (tiny, ~66 MB, CPU-friendly)
RERANKER_MODEL: str = os.getenv(
    "RERANKER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"
)

# Hybrid score weights (must sum to 1.0)
BM25_WEIGHT: float  = float(os.getenv("BM25_WEIGHT",  "0.35"))
FAISS_WEIGHT: float = float(os.getenv("FAISS_WEIGHT", "0.65"))

# Toggle reranker (default false: pure FAISS + BM25 hybrid search runs in ~10ms vs ~1.5s on CPU)
ENABLE_RERANKER: bool = os.getenv("ENABLE_RERANKER", "false").lower() == "true"

# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).parent.parent.parent   # …/MerchVision-PRAN-RFL/

_DEFAULT_CSV_PATHS: List[Path] = [
    Path("itemsdb.csv"),           # CWD (uvicorn launched from project root)
    _REPO_ROOT / "itemsdb.csv",    # absolute fallback
]

# Pre-computed embeddings are persisted here so they survive restarts
_EMBEDDINGS_DIR: Path = Path(
    os.getenv("EMBEDDINGS_DIR", str(_REPO_ROOT / "embeddings"))
)
_EMBEDDINGS_FILE: Path = _EMBEDDINGS_DIR / "product_embeddings.npy"
_META_FILE: Path       = _EMBEDDINGS_DIR / "products_meta.json"


def _find_csv() -> Optional[Path]:
    env_path = os.getenv("ITEMS_DB_CSV")
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return p
        logger.warning(
            "ITEMS_DB_CSV env var points to non-existent file: %s", env_path
        )
    for candidate in _DEFAULT_CSV_PATHS:
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Text pre-processing (abbreviation expansion)
# ---------------------------------------------------------------------------

_ABBR_MAP: Dict[str, str] = {
    "p.apple":   "pineapple",
    "papple":    "pineapple",
    "s.berry":   "strawberry",
    "sberry":    "strawberry",
    "p.granate": "pomegranate",
    "pgranate":  "pomegranate",
    "donat":     "donut",
    "choco":     "chocolate",
    "choc":      "chocolate",
    "vanila":    "vanilla",
    "falvoured": "flavoured",
    "falvor":    "flavor",
    "litchi":    "lychee",
    "bisc":      "biscuit",
    "bisk":      "bisk club",
    "biskclub":  "bisk club",
    "bisc-cream": "cream biscuit",
    "bisc-cracker": "cracker biscuit",
    "choclate":  "chocolate",
    "chocolat":  "chocolate",
    "strwberry": "strawberry",
    "straw":     "strawberry",
    "cury":      "curry",
    "chikn":     "chicken",
}


def _expand_abbreviations(text: str) -> str:
    """Lowercase and expand product-name abbreviations; normalise unit tokens."""
    t = text.lower()
    t = re.sub(r"\b1\s*(?:l|ltr|liter|litre)\b", "1000ml", t)
    t = re.sub(r"\b2\s*(?:l|ltr|liter|litre)\b", "2000ml", t)
    t = re.sub(r"(\d+)\s*ml\b",   r"\1ml",  t)
    t = re.sub(r"(\d+)\s*gm?\b",  r"\1gm",  t)
    t = re.sub(r"(\d+)\s*kg\b",   r"\1kg",  t)
    t = re.sub(r"(\d+)\s*ltr?\b", r"\1ltr", t)
    for abbr, full in _ABBR_MAP.items():
        t = re.sub(rf"\b{re.escape(abbr)}\b", full, t)
    return t


def _tokenize(text: str) -> List[str]:
    """Simple whitespace+punctuation tokenizer for BM25."""
    expanded = _expand_abbreviations(text)
    tokens = re.findall(r"[a-z0-9]+", expanded)
    return tokens


def _build_search_text(row: CatalogueRow) -> str:
    """
    Build the embedding text for a catalogue row.
    Concatenating Item Name + Sub Category + Category gives the model richer
    context (e.g. the word 'Lassi' also associates with '130-Lassi 120-Dairy').
    """
    item_name = _expand_abbreviations(row.get("Item Name", ""))
    sub_cat   = row.get("Sub Category Name", "")
    category  = row.get("Category Name", "")
    parts = [item_name]
    if sub_cat:
        parts.append(sub_cat)
    if category:
        parts.append(category)
    return " | ".join(parts)


# ---------------------------------------------------------------------------
# CSV loading
# ---------------------------------------------------------------------------


def _load_csv(csv_path: Path) -> List[CatalogueRow]:
    """Read itemsdb.csv and return a list of cleaned row dicts."""
    rows: List[CatalogueRow] = []
    with csv_path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            cleaned = {
                k.strip().strip('"'): v.strip().strip('"')
                for k, v in raw.items()
                if k
            }
            if cleaned.get("Item Name"):
                rows.append(cleaned)
    return rows


# ---------------------------------------------------------------------------
# SentenceTransformer model (lazy singleton)
# ---------------------------------------------------------------------------


def _get_model():
    """Return the SentenceTransformer singleton, loading it on first call."""
    global _model
    if _model is None:
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
            logger.info("Loading SentenceTransformer model: %s ...", EMBEDDING_MODEL)
            _model = SentenceTransformer(EMBEDDING_MODEL)
            logger.info("SentenceTransformer model loaded.")
        except ImportError as exc:
            raise RuntimeError(
                "sentence-transformers is not installed. "
                "Add it to requirements.txt and rebuild the Docker image."
            ) from exc
    return _model


# ---------------------------------------------------------------------------
# Cross-Encoder Reranker (lazy singleton)
# ---------------------------------------------------------------------------


def _get_reranker():
    """Return the CrossEncoder singleton, loading it on first call."""
    global _reranker
    if _reranker is None and ENABLE_RERANKER:
        try:
            from sentence_transformers.cross_encoder import CrossEncoder  # type: ignore
            logger.info("Loading Cross-Encoder reranker: %s ...", RERANKER_MODEL)
            _reranker = CrossEncoder(RERANKER_MODEL, max_length=128)
            logger.info("Cross-Encoder reranker loaded.")
        except Exception as exc:
            logger.warning(
                "Could not load Cross-Encoder reranker (%s). "
                "Reranking disabled. Error: %s",
                RERANKER_MODEL, exc,
            )
            _reranker = None
    return _reranker


# ---------------------------------------------------------------------------
# BM25 index
# ---------------------------------------------------------------------------


def _build_bm25_index(catalogue: List[CatalogueRow]) -> None:
    """Build a BM25 index over product Item Names and precompute token sets, flavors, formats."""
    global _bm25, _bm25_corpus, _catalogue_tokens, _catalogue_clean_names, _catalogue_flavors, _catalogue_formats
    try:
        from rank_bm25 import BM25Okapi  # type: ignore
        logger.info("Building BM25 index for %d products ...", len(catalogue))
        _bm25_corpus = [_tokenize(r.get("Item Name", "") + " " + r.get("Sub Category Name", "")) for r in catalogue]
        _bm25 = BM25Okapi(_bm25_corpus)
        
        # Precompute candidate token sets and metadata for sub-millisecond retrieval
        _catalogue_tokens = [set(_tokenize(r.get("Item Name", "") + " " + r.get("Sub Category Name", ""))) for r in catalogue]
        _catalogue_clean_names = [r.get("Item Name", "").strip().lower() for r in catalogue]
        
        _catalogue_flavors = []
        for tok_set in _catalogue_tokens:
            f_set = set()
            for g in FLAVOR_GROUPS:
                if any(f in tok_set for f in g):
                    f_set.add(frozenset(g))
            _catalogue_flavors.append(f_set)
            
        _catalogue_formats = []
        for tok_set in _catalogue_tokens:
            fmt_set = set()
            for g in FORMAT_GROUPS:
                if any(f in tok_set for f in g):
                    fmt_set.add(frozenset(g))
            _catalogue_formats.append(fmt_set)
            
        logger.info("BM25 and precomputed token indexes built successfully for %d products.", len(catalogue))
    except ImportError:
        logger.warning(
            "rank_bm25 is not installed — BM25 disabled. "
            "Add 'rank-bm25' to requirements.txt for hybrid search."
        )
        _bm25 = None
        _bm25_corpus = []
        _catalogue_tokens = [set(_tokenize(r.get("Item Name", ""))) for r in catalogue]
        _catalogue_clean_names = [r.get("Item Name", "").strip().lower() for r in catalogue]
        _catalogue_flavors = [set() for _ in catalogue]
        _catalogue_formats = [set() for _ in catalogue]


def _group_mask(tokens: Set[str], groups: List[Set[str]]) -> int:
    """Bitmask of the variant groups (flavor / format) present in *tokens*."""
    mask = 0
    for bit, g in enumerate(groups):
        if any(f in tokens for f in g):
            mask |= 1 << bit
    return mask


def _build_vector_features() -> None:
    """Precompute inverted token index and flavor/format bitmasks so hybrid scoring is pure numpy."""
    global _token_rows, _flavor_mask, _format_mask, _brand_mask_cache
    postings: Dict[str, List[int]] = {}
    for i, toks in enumerate(_catalogue_tokens):
        for t in toks:
            postings.setdefault(t, []).append(i)
    _token_rows = {t: np.asarray(ix, dtype=np.int64) for t, ix in postings.items()}
    _flavor_mask = np.asarray([_group_mask(t, FLAVOR_GROUPS) for t in _catalogue_tokens], dtype=np.int64)
    _format_mask = np.asarray([_group_mask(t, FORMAT_GROUPS) for t in _catalogue_tokens], dtype=np.int64)
    _brand_mask_cache = {}
    _build_bm25_postings()


def _build_bm25_postings() -> None:
    """Sparse postings for the BM25 index so scoring touches only docs containing each term."""
    global _bm25_postings, _bm25_denom
    _bm25_postings, _bm25_denom = {}, None
    if _bm25 is None:
        return
    postings: Dict[str, Tuple[List[int], List[int]]] = {}
    for i, freqs in enumerate(_bm25.doc_freqs):
        for term, f in freqs.items():
            ix, fx = postings.setdefault(term, ([], []))
            ix.append(i)
            fx.append(f)
    _bm25_postings = {
        t: (np.asarray(ix, dtype=np.int64), np.asarray(fx, dtype=np.float64)) for t, (ix, fx) in postings.items()
    }
    doc_len = np.asarray(_bm25.doc_len, dtype=np.float64)
    _bm25_denom = _bm25.k1 * (1 - _bm25.b + _bm25.b * doc_len / _bm25.avgdl)


def _bm25_get_scores(tokens: List[str]) -> np.ndarray:
    """Exact equivalent of BM25Okapi.get_scores using sparse postings (~20x faster)."""
    if _bm25_denom is None or len(_bm25_denom) != _bm25.corpus_size:
        return np.asarray(_bm25.get_scores(tokens))
    score = np.zeros(_bm25.corpus_size)
    k1p1 = _bm25.k1 + 1
    for q in tokens:
        post = _bm25_postings.get(q)
        if post is None:
            continue
        idx, f = post
        score[idx] += (_bm25.idf.get(q) or 0) * (f * k1p1 / (f + _bm25_denom[idx]))
    return score


def _bm25_scores(query: str, n: int) -> Optional[np.ndarray]:
    """
    Return calibrated BM25 scores for *query* normalized relative to theoretical full match.
    Returns shape (N,) array in [0,1], or None if BM25 unavailable.
    """
    if _bm25 is None:
        return None
    tokens = [t for t in _tokenize(query) if t not in STOP_TOKENS]
    if not tokens:
        tokens = _tokenize(query)
    if not tokens:
        return None
    try:
        from rank_bm25 import BM25Okapi  # type: ignore
        scores: np.ndarray = np.array(_bm25_get_scores(tokens), dtype=np.float32)
        # Normalize relative to an ideal document matching all query tokens
        temp_bm25 = BM25Okapi([tokens])
        perfect_score = float(temp_bm25.get_scores(tokens)[0])
        if perfect_score > 0.01:
            scores = np.clip(scores / perfect_score, 0.0, 1.0)
        elif scores.max() > 0:
            scores = scores / scores.max()
        return scores
    except Exception:
        scores = np.array(_bm25.get_scores(tokens), dtype=np.float32)
        m = scores.max()
        return scores / m if m > 0 else scores


# ---------------------------------------------------------------------------
# Embedding generation & persistence
# ---------------------------------------------------------------------------


def _build_and_save_embeddings(catalogue: List[CatalogueRow]) -> np.ndarray:
    """
    Encode all catalogue rows with SentenceTransformer and save to disk.
    This is called exactly once (at startup or after a CSV update).
    """
    model = _get_model()
    _EMBEDDINGS_DIR.mkdir(parents=True, exist_ok=True)

    logger.info("Generating embeddings for %d products ...", len(catalogue))
    texts = [_build_search_text(row) for row in catalogue]

    embeddings: np.ndarray = model.encode(
        texts,
        normalize_embeddings=True,   # L2-normalise so cosine sim == dot product
        show_progress_bar=False,
        batch_size=64,
    ).astype(np.float32)

    np.save(str(_EMBEDDINGS_FILE), embeddings)
    logger.info("Saved product embeddings -> %s", _EMBEDDINGS_FILE)

    meta = [
        {
            "item_name":         row.get("Item Name", ""),
            "item_code":         row.get("Item Code", ""),
            "sub_category_name": row.get("Sub Category Name", ""),
            "sub_category_code": row.get("Sub Category Code", ""),
            "category_name":     row.get("Category Name", ""),
            "category_code":     row.get("Category Code", ""),
            "item_image_url":    (row.get("Item Image URL") or row.get("item_image_url") or row.get("image_url") or "").strip(),
        }
        for row in catalogue
    ]
    _META_FILE.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info("Saved product metadata -> %s", _META_FILE)

    return embeddings


def _load_saved_embeddings() -> Optional[Tuple[np.ndarray, List[Dict]]]:
    """
    Load pre-computed embeddings + metadata from disk.
    Returns (embeddings, meta_list) on success, or None if missing/corrupt.
    """
    if not _EMBEDDINGS_FILE.is_file() or not _META_FILE.is_file():
        return None
    try:
        embeddings = np.load(str(_EMBEDDINGS_FILE))
        meta       = json.loads(_META_FILE.read_text(encoding="utf-8"))
        if len(embeddings) != len(meta):
            logger.warning(
                "Embeddings/meta size mismatch (%d vs %d) -- will rebuild.",
                len(embeddings), len(meta),
            )
            return None
        logger.info(
            "Loaded embeddings from disk: %d products, dim=%d.",
            len(embeddings), embeddings.shape[1],
        )
        return embeddings, meta
    except Exception as exc:
        logger.warning("Could not load saved embeddings (%s) -- will rebuild.", exc)
        return None


# ---------------------------------------------------------------------------
# Category & sub-category index
# ---------------------------------------------------------------------------


def _build_category_index() -> None:
    """Build fast lookup indexes: sub_category_code -> [indices], category_code -> [indices]."""
    global _subcat_index, _cat_index
    _subcat_index = {}
    _cat_index = {}
    for i, row in enumerate(_catalogue):
        sc = row.get("Sub Category Code", "").strip()
        cc = row.get("Category Code", "").strip()
        if sc:
            _subcat_index.setdefault(sc, []).append(i)
        if cc:
            _cat_index.setdefault(cc, []).append(i)


# ---------------------------------------------------------------------------
# Public: load_items_db
# ---------------------------------------------------------------------------


def load_items_db(force: bool = False) -> int:
    """
    Initialise the hybrid catalogue search engine.

    Steps:
      1. Read itemsdb.csv into memory.
      2. Load pre-computed FAISS embeddings from disk, or generate+save them.
      3. Build BM25 index from product names.
      4. Build category/sub-category lookup indexes.
      5. Warm up Cross-Encoder reranker (lazy, first-use load).

    Args:
        force: If True, always regenerate embeddings even if saved ones exist.

    Returns:
        Number of products loaded.
    """
    if _loaded and not force:
        return len(_catalogue)

    with _load_lock:
        if _loaded and not force:
            return len(_catalogue)
        return _load_items_db_locked(force)


def _load_items_db_locked(force: bool) -> int:
    global _catalogue, _embeddings, _loaded, _row_index_by_id

    csv_path = _find_csv()
    if csv_path is None:
        logger.warning(
            "itemsdb.csv not found -- catalogue search disabled. "
            "Set ITEMS_DB_CSV env var or place itemsdb.csv in the project root."
        )
        _catalogue, _embeddings, _loaded = [], None, True
        return 0

    try:
        _catalogue = _load_csv(csv_path)
        logger.info("Loaded %d products from %s", len(_catalogue), csv_path)
    except Exception as exc:
        logger.error("Failed to read itemsdb.csv: %s", exc)
        _catalogue, _embeddings, _loaded = [], None, True
        return 0

    # FAISS embeddings
    try:
        if force:
            _embeddings = _build_and_save_embeddings(_catalogue)
        else:
            saved = _load_saved_embeddings()
            if saved is None:
                _embeddings = _build_and_save_embeddings(_catalogue)
            else:
                _embeddings, saved_meta = saved
                if len(saved_meta) != len(_catalogue):
                    logger.info(
                        "CSV row count changed (%d -> %d) -- rebuilding embeddings.",
                        len(saved_meta), len(_catalogue),
                    )
                    _embeddings = _build_and_save_embeddings(_catalogue)
    except Exception as exc:
        logger.warning(
            "Embedding initialization skipped (%s). Using BM25 and token search fallback.",
            exc,
        )
        _embeddings = None

    # BM25 index + vectorised scoring features
    _build_bm25_index(_catalogue)
    _build_vector_features()

    # Category indexes + result cache invalidation
    _build_category_index()
    _row_index_by_id = {id(row): i for i, row in enumerate(_catalogue)}
    _cached_search.cache_clear()
    _infer_subcat_codes.cache_clear()
    logger.info(
        "Category index built: %d sub-categories, %d categories.",
        len(_subcat_index), len(_cat_index),
    )

    # Warm up models into memory eagerly so incoming requests have ZERO cold start
    try:
        model = _get_model()
        # One dummy forward pass initialises torch kernels/threads so the first
        # real request does not pay ~100-300 ms of lazy initialisation.
        model.encode(["warm up"], normalize_embeddings=True, show_progress_bar=False)
        if ENABLE_RERANKER:
            _get_reranker()
    except Exception as exc:
        logger.warning("Model warm-up note: %s", exc)

    _loaded = True
    return len(_catalogue)


# ---------------------------------------------------------------------------
# Core: FAISS cosine similarity (global)
# ---------------------------------------------------------------------------


def _faiss_scores_global(query: str) -> Optional[np.ndarray]:
    """
    Encode *query* and return cosine similarity scores for all catalogue rows.
    Returns shape (N,) float32 array (already normalised, range roughly 0-1).
    """
    if _embeddings is None or not _catalogue:
        return None
    model = _get_model()
    expanded = _expand_abbreviations(query.strip())
    q_vec: np.ndarray = model.encode(
        expanded, normalize_embeddings=True
    ).astype(np.float32)
    return _embeddings @ q_vec   # shape (N,)


# ---------------------------------------------------------------------------
# Core: Hybrid score for a subset of indices
# ---------------------------------------------------------------------------


def _hybrid_search_indices(
    query: str,
    candidate_indices: List[int],
    top_k: int,
    threshold: float = SIMILARITY_THRESHOLD,
    q_vec: Optional[np.ndarray] = None,
    bm25_global: Optional[np.ndarray] = None,
) -> List[Tuple[float, CatalogueRow]]:
    """
    Compute Hybrid (BM25 + FAISS) scores restricted to *candidate_indices*.

    Hybrid score = FAISS_WEIGHT * faiss_score + BM25_WEIGHT * bm25_score

    Returns:
        List of (hybrid_score, CatalogueRow) sorted descending, above threshold.
    """
    if not _catalogue or not candidate_indices:
        return []

    idx_array = np.array(candidate_indices, dtype=np.int32)

    # --- BM25 scores for the subset (reuse pre-computed if provided) ---
    if bm25_global is None:
        bm25_global = _bm25_scores(query, len(_catalogue))

    # Extract query content tokens, flavors, and formats
    q_content_tokens = [t for t in _tokenize(query) if t not in STOP_TOKENS]
    if not q_content_tokens:
        q_content_tokens = _tokenize(query)
    q_tokens_set = set(q_content_tokens)
    len_q = max(len(q_content_tokens), 1)

    clean_q = query.strip().lower()

    q_flavor_mask = _group_mask(q_tokens_set, FLAVOR_GROUPS)
    q_format_mask = _group_mask(q_tokens_set, FORMAT_GROUPS)

    # Dense semantic embedding similarity if available
    faiss_sub = None
    if _embeddings is not None:
        if q_vec is None:
            try:
                model = _get_model()
                expanded = _expand_abbreviations(query.strip())
                q_vec = model.encode(
                    expanded, normalize_embeddings=True, show_progress_bar=False
                ).astype(np.float32)
            except Exception:
                q_vec = None
        if q_vec is not None:
            faiss_sub = (_embeddings[idx_array] @ q_vec).astype(np.float32)

    # Calibrated hybrid score for all candidates at once (vectorised; identical
    # arithmetic to the former per-row loop, ~30x faster on the global fallback).
    if bm25_global is not None:
        in_range = idx_array < len(bm25_global)
        bm25_sub = np.zeros(len(idx_array), dtype=np.float64)
        bm25_sub[in_range] = bm25_global[idx_array[in_range]].astype(np.float64)
    else:
        bm25_sub = np.zeros(len(idx_array), dtype=np.float64)

    # Content token recall (overlap of query tokens with each row's tokens)
    overlap_full = np.zeros(len(_catalogue), dtype=np.float64)
    for tok in q_tokens_set:
        rows = _token_rows.get(tok)
        if rows is not None:
            overlap_full[rows] += 1.0
    recall = overlap_full[idx_array] / len_q

    if faiss_sub is not None:
        base = FAISS_WEIGHT * faiss_sub.astype(np.float64) + BM25_WEIGHT * (0.50 * bm25_sub + 0.50 * recall)
    else:
        base = 0.50 * bm25_sub + 0.50 * recall

    # 1. Exact phrase match boost
    names = _catalogue_clean_names
    phrase = np.fromiter(
        ((clean_q in names[i] or names[i] in clean_q) for i in candidate_indices),
        dtype=bool, count=len(candidate_indices),
    )
    base = np.where(phrase, base + 0.15, base)

    # 2. Flavor conflict penalty (e.g. Chocolate vs Orange / Strawberry)
    if q_flavor_mask:
        it_flv = _flavor_mask[idx_array]
        base = np.where((it_flv != 0) & ((it_flv & q_flavor_mask) == 0), base - 0.40, base)

    # 3. Format conflict penalty (e.g. Wafer vs Cake / Rusk)
    if q_format_mask:
        it_fmt = _format_mask[idx_array]
        base = np.where((it_fmt != 0) & ((it_fmt & q_format_mask) == 0), base - 0.35, base)

    hybrid = np.clip(base, 0.0, 1.0).astype(np.float32)

    # Sort descending by hybrid score
    sorted_order = np.argsort(hybrid)[::-1]

    results: List[Tuple[float, CatalogueRow]] = []
    for pos in sorted_order:
        score = float(hybrid[pos])
        if score < threshold and results:
            break
        orig_idx = int(idx_array[pos])
        if orig_idx < len(_catalogue):
            results.append((score, _catalogue[orig_idx]))
        if len(results) >= top_k:
            break

    return results


def _hybrid_search_global(
    query: str,
    top_k: int,
    threshold: float = SIMILARITY_THRESHOLD,
    q_vec: Optional[np.ndarray] = None,
    bm25_global: Optional[np.ndarray] = None,
) -> List[Tuple[float, CatalogueRow]]:
    """Global hybrid search across all catalogue rows (Step 3 fallback)."""
    if not _catalogue:
        return []

    all_indices = list(range(len(_catalogue)))
    return _hybrid_search_indices(
        query, all_indices, top_k=top_k * 2, threshold=threshold, q_vec=q_vec, bm25_global=bm25_global
    )


# ---------------------------------------------------------------------------
# Brand & sub-category keyword extraction helpers
# ---------------------------------------------------------------------------

# Common brand keywords found in product names (case-insensitive)
_KNOWN_BRANDS: List[str] = [
    "pran", "fresh", "rfl", "bisk club", "moo", "frooto", "mr noodles",
    "acme", "aci", "frutika", "igloo", "danish", "bashundhara",
]


def _extract_brand_tokens(product_name: str) -> Set[str]:
    """
    Return lowercase brand tokens found in *product_name*.
    E.g. "PRAN Lassi Strawberry 200ml" -> {"pran"}
    """
    name_lower = product_name.lower()
    found: Set[str] = set()
    for brand in _KNOWN_BRANDS:
        if brand in name_lower:
            found.add(brand)
    return found


def _row_contains_brand(row: CatalogueRow, brand_tokens: Set[str]) -> bool:
    """
    True if Item Name or Sub Category Name contains any of the brand tokens.
    In PRAN's catalogue, items without an explicit corporate brand prefix
    (e.g. 'Pomegranate TP 1000ml', 'Drinko', 'Frooto', 'All Time')
    belong to PRAN unless they have an explicit competing brand prefix.
    """
    if not brand_tokens:
        return True   # no brand filter → accept all
    combined_name = (
        row.get("Item Name", "") + " " + row.get("Sub Category Name", "")
    ).lower()
    if any(b in combined_name for b in brand_tokens):
        return True
    if "pran" in brand_tokens:
        competing_brands = {"fresh", "danish", "acme", "aci", "igloo", "bashundhara"}
        if not any(cb in combined_name for cb in competing_brands):
            return True
    return False


def _brand_mask(brand_tokens: Set[str]) -> np.ndarray:
    """Cached boolean mask of catalogue rows accepted by _row_contains_brand for *brand_tokens*."""
    key = frozenset(brand_tokens)
    mask = _brand_mask_cache.get(key)
    if mask is None or len(mask) != len(_catalogue):
        mask = np.fromiter(
            (_row_contains_brand(row, brand_tokens) for row in _catalogue),
            dtype=bool, count=len(_catalogue),
        )
        _brand_mask_cache[key] = mask
    return mask


# Sub-category keyword hints: words in detected product name -> sub-cat keywords.
# Maps a trigger word (must appear in detected name) to a list of sub-category
# or category name fragments to look for (case-insensitive substring match).
_SUBCAT_KEYWORD_HINTS: List[Tuple[str, List[str]]] = [
    ("wafer",       ["wafer", "300"]),
    ("bisk",        ["bisc", "wafer", "crack", "cookie", "145"]),
    ("biscuit",     ["bisc", "cookie", "crack", "145"]),
    ("cream",       ["bisc-cream", "cream", "272"]),
    ("marie",       ["bisc-crack", "marie", "273", "274"]),
    ("cracker",     ["bisc-crack", "cracker", "274"]),
    ("shero",       ["bisc-cream", "272", "145"]),
    ("mama",        ["wafer", "300"]),
    ("europa",      ["wafer", "300", "146"]),
    ("potata",      ["potata", "bisc", "snack", "130", "145"]),
    ("toast",       ["toast", "147"]),
    ("rusk",        ["toast", "rusk", "147"]),
    ("cake",        ["cake", "bakery", "146"]),
    ("lassi",       ["lassi", "120"]),
    ("yogurt",      ["lassi", "yogurt", "120"]),
    ("juice",       ["juice", "ju-", "ju ", "jus", "frooto", "110", "112"]),
    ("frooto",      ["frooto", "jus", "juice", "060", "110"]),
    ("drinko",      ["drinko", "015", "105"]),
    ("drink",       ["drink", "dr-", "dr ", "ju-", "ju ", "jus", "frooto", "bever", "105", "116"]),
    ("noodle",      ["noodle", "130"]),
    ("oil",         ["oil", "140"]),
    ("chips",       ["chips", "snack", "130"]),
    ("chocolate",   ["choc", "272", "300"]),
    ("candy",       ["candy", "confect", "160"]),
    ("sauce",       ["sauce", "180"]),
    ("mustard",     ["mustard", "140", "150"]),
]


@lru_cache(maxsize=4096)
def _infer_subcat_codes(product_name: str) -> List[str]:
    """
    Given a detected product name, return a priority list of Sub Category Codes
    to search within first.

    Strategy:
      1. Find keyword hints matching the product name.
      2. For each hint, find all sub-category codes whose Sub Category Name
         or Category Name contains any of the hint fragments.
    Returns a deduplicated list of sub-category codes (may be empty).
    """
    name_lower = product_name.lower()
    matched_fragments: List[str] = []

    # If explicitly lassi or yogurt, do not include broad beverage/juice hints
    is_lassi = "lassi" in name_lower or "yogurt" in name_lower

    for trigger, fragments in _SUBCAT_KEYWORD_HINTS:
        if trigger in name_lower:
            if is_lassi and trigger in ("drink", "juice", "fruit"):
                continue
            matched_fragments.extend(fragments)

    if not matched_fragments:
        return []

    matched_codes: List[str] = []
    seen: Set[str] = set()
    for code, indices in _subcat_index.items():
        if not indices:
            continue
        first_row = _catalogue[indices[0]]
        cat_search_text = (
            first_row.get("Sub Category Name", "")
            + " "
            + first_row.get("Category Name", "")
        ).lower()
        for frag in matched_fragments:
            if frag in cat_search_text and code not in seen:
                matched_codes.append(code)
                seen.add(code)
                break

    return matched_codes


# ---------------------------------------------------------------------------
# Cross-Encoder Reranker
# ---------------------------------------------------------------------------


def _rerank(
    query: str,
    candidates: List[Tuple[float, CatalogueRow]],
    top_k: int,
) -> List[Tuple[float, CatalogueRow]]:
    """
    Pass *candidates* through the Cross-Encoder reranker for better final ranking.

    If the reranker is unavailable (not installed / ENABLE_RERANKER=false)
    or if the top candidate already has high confidence (>= 0.82),
    the original hybrid-scored list is returned with clamped confidence scores in [0, 1].

    Args:
        query:      The detected product name string.
        candidates: List of (hybrid_score, row) sorted by hybrid score.
        top_k:      How many results to return.

    Returns:
        Re-sorted (confidence, row) list, truncated to top_k.
    """
    if not candidates:
        return []

    # Fast-path bypass: If top match is already very confident (>= 0.82), skip heavy Cross-Encoder
    if candidates[0][0] >= 0.82 or len(candidates) == 1:
        return [
            (round(max(min(float(s), 1.0), 0.0), 4), row)
            for s, row in candidates[:top_k]
        ]

    reranker = _get_reranker()
    if reranker is None:
        return [
            (round(max(min(float(s), 1.0), 0.0), 4), row)
            for s, row in candidates[:top_k]
        ]

    # Build (query, product_name) pairs for the cross-encoder
    pairs = [
        (query, row.get("Item Name", ""))
        for _, row in candidates
    ]
    try:
        raw_scores: List[float] = reranker.predict(pairs).tolist()
    except Exception as exc:
        logger.warning("Reranker prediction failed (%s); using hybrid scores.", exc)
        return [
            (round(max(min(float(s), 1.0), 0.0), 4), row)
            for s, row in candidates[:top_k]
        ]

    # Sigmoid mapping: 1 / (1 + exp(-logit)) -> calibrated confidence in [0.0, 1.0]
    def _sigmoid(logit: float) -> float:
        clipped = max(min(logit, 30.0), -30.0)
        return 1.0 / (1.0 + math.exp(-clipped))

    confidences = [round(_sigmoid(float(s)), 4) for s in raw_scores]

    ranked = sorted(
        zip(confidences, [row for _, row in candidates]),
        key=lambda t: t[0],
        reverse=True,
    )
    logger.debug(
        "Reranked %d candidates -> top: %s (confidence: %.4f)",
        len(candidates),
        ranked[0][1].get("Item Name", "?") if ranked else "?",
        ranked[0][0] if ranked else 0.0,
    )
    return ranked[:top_k]


# ---------------------------------------------------------------------------
# 3-Step Priority + Hybrid Search Pipeline
# ---------------------------------------------------------------------------


def _priority_search(
    product_name: str,
    top_k: int = DEFAULT_TOP_K,
    q_vec: Optional[np.ndarray] = None,
) -> List[Tuple[float, CatalogueRow]]:
    """
    Full pipeline:

    Step 1: Sub-Category filter + Brand filter → Hybrid (BM25 + FAISS)
    Step 2: Brand-only filter (all categories) → Hybrid, merged with Step 1
    Step 3: Global hybrid fallback
    ────────────────────────────────────────────────────────────
    Cross-Encoder Reranker applied to final candidate pool (with high-confidence fast-path).

    Returns deduplicated (score, CatalogueRow) list, best first.
    """
    FALLBACK_THRESHOLD = 3   # min good matches before skipping to reranker

    # Pre-encode query vector and BM25 scores once so Step 1, 2, and 3 do not re-calculate redundantly
    if q_vec is None and _embeddings is not None:
        try:
            model = _get_model()
            expanded = _expand_abbreviations(product_name.strip())
            q_vec = model.encode(
                expanded, normalize_embeddings=True, show_progress_bar=False
            ).astype(np.float32)
        except Exception as exc:
            logger.warning("Encoding failed in _priority_search (%s)", exc)
            q_vec = None

    bm25_global = _bm25_scores(product_name, len(_catalogue))
    brand_tokens = _extract_brand_tokens(product_name)
    subcat_codes = _infer_subcat_codes(product_name)

    # ---- Step 1: sub-category + brand -----------------------------------
    step1_results: List[Tuple[float, CatalogueRow]] = []
    brand_ok = _brand_mask(brand_tokens) if brand_tokens else None
    if subcat_codes:
        candidate_idx: List[int] = []
        for code in subcat_codes:
            for idx in _subcat_index.get(code, []):
                if brand_ok is None or brand_ok[idx]:
                    candidate_idx.append(idx)

        if candidate_idx:
            step1_results = _hybrid_search_indices(
                product_name,
                candidate_idx,
                top_k=top_k * 2,   # fetch extra so reranker has more to work with
                q_vec=q_vec,
                bm25_global=bm25_global,
            )
            logger.debug(
                "Step 1 (sub-cat+brand) for '%s': %d candidates -> %d results (codes=%s)",
                product_name, len(candidate_idx), len(step1_results), subcat_codes,
            )

    seen_codes: Set[str] = {row.get("Item Code", "") for _, row in step1_results}
    merged: List[Tuple[float, CatalogueRow]] = list(step1_results)

    if len(merged) >= FALLBACK_THRESHOLD:
        return _rerank(product_name, merged, top_k)

    # ---- Step 2: brand-only (all categories) ----------------------------
    if brand_tokens:
        brand_candidate_idx: List[int] = [
            int(i) for i in np.flatnonzero(brand_ok)
            if _catalogue[i].get("Item Code", "") not in seen_codes
        ]
        if brand_candidate_idx:
            brand_results = _hybrid_search_indices(
                product_name,
                brand_candidate_idx,
                top_k=top_k * 2,
                q_vec=q_vec,
                bm25_global=bm25_global,
            )
            logger.debug(
                "Step 2 (brand-only) for '%s': %d candidates -> %d results",
                product_name, len(brand_candidate_idx), len(brand_results),
            )
            for score, row in brand_results:
                code = row.get("Item Code", "")
                if code not in seen_codes:
                    merged.append((score, row))
                    seen_codes.add(code)
                if len(merged) >= top_k * 2:
                    break

    if len(merged) >= FALLBACK_THRESHOLD:
        merged.sort(key=lambda t: t[0], reverse=True)
        return _rerank(product_name, merged, top_k)

    # ---- Step 3: global fallback ----------------------------------------
    logger.debug(
        "Step 3 (global fallback) for '%s': only %d results so far",
        product_name, len(merged),
    )
    global_results = _hybrid_search_global(product_name, top_k=top_k * 2, q_vec=q_vec, bm25_global=bm25_global)
    for score, row in global_results:
        code = row.get("Item Code", "")
        if code not in seen_codes:
            merged.append((score, row))
            seen_codes.add(code)
        if len(merged) >= top_k * 2:
            break

    merged.sort(key=lambda t: t[0], reverse=True)
    return _rerank(product_name, merged, top_k)


# ---------------------------------------------------------------------------
# Direct item-code lookup
# ---------------------------------------------------------------------------


def _lookup_by_code(code: str) -> List[CatalogueRow]:
    """Exact match on Item Code, Sub Category Code, or Category Code."""
    return [
        r for r in _catalogue
        if r.get("Item Code") == code
        or r.get("Sub Category Code") == code
        or r.get("Category Code") == code
    ]


# ---------------------------------------------------------------------------
# Public: search_item & search_item_with_scores
# ---------------------------------------------------------------------------


class _SearchCache:
    """Thread-safe LRU of search results stored as (score, row_index) tuples.

    Indices (not item codes) are stored so a hit needs no catalogue scan, and
    the cache is cleared whenever the catalogue is (re)loaded.
    """

    def __init__(self, maxsize: int = 4096):
        self._maxsize = maxsize
        self._data: "OrderedDict[Tuple[str, int], Tuple[Tuple[float, int], ...]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Tuple[str, int]) -> Optional[Tuple[Tuple[float, int], ...]]:
        with self._lock:
            hit = self._data.get(key)
            if hit is not None:
                self._data.move_to_end(key)
            return hit

    def put(self, key: Tuple[str, int], value: Tuple[Tuple[float, int], ...]) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def cache_clear(self) -> None:
        with self._lock:
            self._data.clear()


_cached_search = _SearchCache()
_row_index_by_id: Dict[int, int] = {}   # id(row dict) -> catalogue index


def _encode_queries(names: List[str]) -> List[Optional[np.ndarray]]:
    """Encode query names in ONE batched forward pass (None per name if encoding unavailable)."""
    if _embeddings is None or not names:
        return [None] * len(names)
    try:
        model = _get_model()
        vecs = model.encode(
            [_expand_abbreviations(n) for n in names],
            normalize_embeddings=True,
            batch_size=max(32, len(names)),
            show_progress_bar=False,
        ).astype(np.float32)
        return list(vecs)
    except Exception as exc:
        logger.warning("Batch query encoding failed (%s); falling back to per-query encoding.", exc)
        return [None] * len(names)


def _search_and_cache(clean: str, top_k: int, q_vec: Optional[np.ndarray]) -> List[Tuple[float, CatalogueRow]]:
    res = _priority_search(clean, top_k=top_k, q_vec=q_vec)
    _cached_search.put(
        (clean, top_k),
        tuple((round(float(score), 4), _row_index_by_id.get(id(row), -1)) for score, row in res),
    )
    return [(round(float(score), 4), row) for score, row in res]


def _from_cache(hit: Tuple[Tuple[float, int], ...]) -> List[Tuple[float, CatalogueRow]]:
    return [(score, _catalogue[i]) for score, i in hit if 0 <= i < len(_catalogue)]


def enrich_names(names: List[str], top_k: int = DEFAULT_TOP_K) -> List[List[Tuple[float, CatalogueRow]]]:
    """
    Catalogue matches for many product names at once.

    Cache hits are served instantly; all misses are embedded in a single batched
    forward pass (vs. one encoder call per product), then searched and cached.
    """
    if not _loaded:
        load_items_db()
    results: List[List[Tuple[float, CatalogueRow]]] = [[] for _ in names]
    misses: Dict[str, List[int]] = {}
    for i, raw in enumerate(names):
        clean = (raw or "").strip()
        if not clean:
            continue
        if clean.isdigit():
            results[i] = [(1.0, r) for r in _lookup_by_code(clean)[:top_k]]
            continue
        hit = _cached_search.get((clean, top_k))
        if hit is not None:
            results[i] = _from_cache(hit)
        else:
            misses.setdefault(clean, []).append(i)

    if misses:
        miss_names = list(misses.keys())
        for clean, q_vec in zip(miss_names, _encode_queries(miss_names)):
            matches = _search_and_cache(clean, top_k, q_vec)
            for i in misses[clean]:
                results[i] = matches
    return results


def search_item_with_scores(
    product_name: str,
    top_k: int = DEFAULT_TOP_K,
    q_vec: Optional[np.ndarray] = None,
) -> List[Tuple[float, CatalogueRow]]:
    """
    Find best-matching catalogue rows with calibrated confidence [0.0 - 1.0]
    for a given product name using the hybrid pipeline:
      1. Sub-category + brand filter   → BM25 + FAISS hybrid
      2. Brand-only filter             → BM25 + FAISS hybrid (fallback)
      3. Global hybrid                 → global fallback
      4. Cross-Encoder reranker        → final ordering & sigmoid confidence

    Returns:
        List of (confidence, CatalogueRow) tuples, best match first.
    """
    if not _loaded:
        load_items_db()

    clean = (product_name or "").strip()
    if not clean:
        return []

    if clean.isdigit():
        return [(1.0, r) for r in _lookup_by_code(clean)[:top_k]]

    hit = _cached_search.get((clean, top_k))
    if hit is not None:
        return _from_cache(hit)
    return _search_and_cache(clean, top_k, q_vec)


def search_item(product_name: str, top_k: int = DEFAULT_TOP_K) -> List[CatalogueRow]:
    """Return catalogue rows for product name (backward compatible)."""
    return [row for _, row in search_item_with_scores(product_name, top_k=top_k)]


# ---------------------------------------------------------------------------
# Public: search_catalogue
# ---------------------------------------------------------------------------


def search_catalogue(query: str, limit: int = 20) -> List[Dict[str, Any]]:
    """
    Keyword/semantic search used by GET /catalogue/search.

    Returns a list of dicts with keys:
      sub_category_name, sub_category_code, category_name, category_code,
      item_name, item_code, confidence
    """
    clean = (query or "").strip()
    if not clean:
        return []

    if clean.isdigit():
        direct = _lookup_by_code(clean)
        if direct:
            return [_row_to_suggestion(r, confidence=1.0) for r in direct[:limit]]

    matches = search_item_with_scores(clean, top_k=limit)
    return [_row_to_suggestion(r, confidence=score) for score, r in matches]


def _row_to_suggestion(
    row: CatalogueRow, confidence: Optional[float] = None
) -> Dict[str, Any]:
    img_url = (
        row.get("Item Image URL")
        or row.get("item_image_url")
        or row.get("image_url")
        or ""
    ).strip()
    sug: Dict[str, Any] = {
        "sub_category_name":  row.get("Sub Category Name", "") or row.get("sub_category_name", ""),
        "sub_category_code":  row.get("Sub Category Code", "") or row.get("sub_category_code", ""),
        "category_name":      row.get("Category Name", "") or row.get("category_name", ""),
        "category_code":      row.get("Category Code", "") or row.get("category_code", ""),
        "item_name":          row.get("Item Name", "") or row.get("item_name", ""),
        "item_code":          row.get("Item Code", "") or row.get("item_code", ""),
        "item_image_url":     img_url,
    }
    if confidence is not None:
        sug["confidence"] = round(float(confidence), 4)
    return sug


# ---------------------------------------------------------------------------
# Public: enrich_product / enrich_products
# ---------------------------------------------------------------------------


def enrich_product(
    product_name: str,
    top_k: int = DEFAULT_TOP_K,
    q_vec: Optional[np.ndarray] = None,
) -> List[Tuple[float, CatalogueRow]]:
    """Return up to top_k best-matching (confidence, CatalogueRow) tuples for a product name."""
    return search_item_with_scores(product_name, top_k=top_k, q_vec=q_vec)


def enrich_products(products: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Enrich a list of AI-detected products with catalogue suggestions and confidence scores.

    High performance batching:
      - Encodes ALL detected product names in a single batch forward pass (~10-15ms)
      - Reuses pre-computed query vectors across hybrid steps (zero redundant encodes)
      - Employs fast-path bypass for confident matches (>=0.82)
    """
    if not _loaded:
        load_items_db()
        if not _catalogue:
            return [
                dict(p, catalogue_suggestions=[], matched=False) for p in products
            ]

    clean_names = [str(p.get("product_name", "")).strip() for p in products]
    all_matches = enrich_names(clean_names, top_k=DEFAULT_TOP_K)

    enriched: List[Dict[str, Any]] = []
    for product, matches in zip(products, all_matches):
        p = dict(product)
        if matches:
            p["catalogue_suggestions"] = [
                _row_to_suggestion(row, confidence=score)
                for score, row in matches
            ]
            p["matched"] = True
        else:
            p["catalogue_suggestions"] = []
            p["matched"] = False
        enriched.append(p)
    return enriched


# ---------------------------------------------------------------------------
# Public: get_catalogue_stats
# ---------------------------------------------------------------------------


def get_catalogue_stats() -> Dict[str, Any]:
    """Return summary statistics of the loaded catalogue and search engine."""
    if not _loaded:
        load_items_db()
    sub_cats = {r.get("Sub Category Name") for r in _catalogue if r.get("Sub Category Name")}
    cats     = {r.get("Category Name") for r in _catalogue if r.get("Category Name")}
    return {
        "total_items":          len(_catalogue),
        "total_sub_categories": len(sub_cats),
        "total_categories":     len(cats),
        "embedding_model":      EMBEDDING_MODEL,
        "reranker_model":       RERANKER_MODEL if ENABLE_RERANKER else "disabled",
        "bm25_enabled":         _bm25 is not None,
        "embeddings_loaded":    _embeddings is not None,
        "similarity_threshold": SIMILARITY_THRESHOLD,
        "bm25_weight":          BM25_WEIGHT,
        "faiss_weight":         FAISS_WEIGHT,
    }


# ---------------------------------------------------------------------------
# Utility: rebuild on demand
# ---------------------------------------------------------------------------


def rebuild_embeddings() -> int:
    """
    Force a full re-generation of embeddings from the current itemsdb.csv.
    Call this after updating the CSV without restarting the server.

    Returns:
        Number of products embedded.
    """
    global _loaded
    _loaded = False
    load_items_db(force=True)
    return len(_catalogue)
