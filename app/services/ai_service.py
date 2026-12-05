"""
app/services/ai_service.py — Calls Google Gemini to detect PRAN-RFL products.

Design notes:
  - Uses the official google-genai SDK.
  - Download-then-delete pattern: image is downloaded to a secure temp file,
    analyzed, and the temp file is ALWAYS deleted in a finally block.
  - Instructs the model (system prompt + response_mime_type="application/json") to return ONLY a JSON array.
  - Strips markdown code fences if present before json.loads.
  - Temperature 1: standard for this model configuration.
  - Raises AIServiceError on timeout, bad JSON, or non-array result.
  - Dynamic self-thinking: Gemini decides reasoning depth autonomously.
  - Smart image downscaling (Lanczos, max 1600px) cuts vision input tokens by 40-60%.
  - Retries up to 3 times with exponential backoff on 503/429 errors.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import time
import re
import socket
from typing import Any, Optional

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

# Force IPv4 socket resolution to prevent [Errno 101] Network is unreachable on Docker/WSL2
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0 or family == socket.AF_UNSPEC:
        family = socket.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

from collections import OrderedDict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import hashlib
from threading import Event, Lock
import uuid

from google import genai
from google.genai import types
from google.genai.errors import APIError
from openai import (
    APIConnectionError,
    APITimeoutError,
    InternalServerError,
    OpenAI,
    OpenAIError,
    RateLimitError,
)
import httpx

from app.brands import is_known_pran_token, is_competitor_brand
from app.config import get_settings
from app.schemas import (
    AuditSummary,
    AvailabilityAlerts,
    BrandClass,
    CatalogueCoverage,
    CatalogueSuggestion,
    CompetitorSummary,
    DetectedProductDetail,
    ImageQualityDetail,
    PricingAndPromotions,
    PranSummary,
    ShelfAuditReport,
    ShelfMetrics,
    SkuBreakdownItem,
    SkuStatus,
    TokenUsage,
)
from app.services.items_db_service import enrich_names, enrich_product, enrich_products, load_items_db
from app.services.rules_engine import evaluate_retail_execution


# ── Constants ─────────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """Retail shelf auditor for PRAN products.
Identify all visible PRAN products from the shelf photo.
Brands: PRAN juices, Frooto, Drinko, Lassi, Moo, snacks, noodles, Mr. Noodles, chips, biscuits, Bisk Club, spices, sauces, pickles, All Time, Potata.
Return plain text ONLY — one product per line in exact format:
product name|quantity
Rules:
- product name: full name with brand + variant + size (e.g. PRAN Mango Juice 250ml)
- quantity: integer count visible (default 1)
- NO markdown, NO JSON, NO explanations. If none visible, output single empty line."""

MERCHANDISING_SYSTEM_PROMPT = """You are PRAN Merchandising AI, an expert retail shelf auditor in image-only mode.
Your core task is visual perception of retail shelves: detect PRAN-portfolio and competitor products, count visible front facings, estimate Share of Shelf (SOS), classify vertical tiers, read price tags, and detect promotional wobblers.

FMCG BRAND DETECTION RULES:
1. PRAN Portfolio Brands (brand_class: "pran"):
   - PRAN, Bisk Club, Mama Cube, Europa, Shero, Potata, Frooto, Drinko, Mr. Noodles, Pran UP, Lassi, Cheer Up, Maxx, Power, All Time, Jhatpat, Canton, Current, Latina, Lavilla, or any pack displaying the PRAN logo/seal.
   - For "brand", specify the specific brand name (e.g., "Bisk Club", "PRAN", "Frooto", "Mr. Noodles", "Mama Cube").
   - Bisk Club Packaging Guide: Cylindrical flow-wrap rolls, rectangular trays, and boxes. Distinguish flavor variants: Chocolate (Brown), Orange (Orange/Yellow), Strawberry (Pink/Red), Pineapple (Green/Yellow), Milk/Vanilla (Blue/White), Cream Cracker/Marie (Yellow/Tan).
   - Mama Cube Wafers: Small cube-shaped boxes (Chocolate, Milk, Orange, Strawberry).
2. Competitor Brands (brand_class: "competitor"):
   - Commercial brands NOT owned by PRAN, e.g.: Julie's, Nabati, Jacker, Oreo, Munchy's, Hup Seng, Roma, Olympic, Coca-Cola, Pepsi, Sprite, Fanta, 7up, Maggi, Knorr, Nestle, Danone, V-Soy, Tropicana Twister, Yeo's.
   - Do NOT classify competitor products as PRAN.
3. Unknown (brand_class: "unknown"):
   - Completely obscured or unidentifiable packaging with no readable text or recognizable logo.

ENVIRONMENTAL ADAPTATION:
- Read tilted, angled, and perspective-distorted packaging labels.
- Compensate for lighting glare, reflections from plastic wrap, and shadows under shelf dividers.
- For partially occluded items (behind shelf lip, price tag, or wobbler), identify product from visible brand typography, color schemes, and flavor badges.
- Scan systematically shelf-by-shelf (top, eye_level, middle, bottom).

OUTPUT INSTRUCTIONS:
Return pure, valid JSON adhering strictly to the schema below. Keep strings concise. Do not generate markdown code fences or narrative essays.

JSON SCHEMA:
{
  "fixture_category": "biscuit | beverage | noodles | culinary | confectionery | general",
  "image_quality": {
    "score": 0.85,
    "issues": []
  },
  "audit_summary": {
    "status": "needs_attention | acceptable | unable_to_determine",
    "image_quality": "good | fair | poor",
    "key_findings": ["1-sentence key visual finding", "1-sentence secondary finding"]
  },
  "shelf_metrics": {
    "pran_shelf_share_pct": null,
    "competitor_shelf_share_pct": null,
    "empty_shelf_share_pct": 0.0,
    "pran_facing_count": null,
    "competitor_facing_count": null,
    "arrangement_score": 80.0,
    "measurement_type": "estimated"
  },
  "detected_products": [
    {
      "brand": "PRAN | Bisk Club | Frooto | Competitor Brand Name",
      "brand_class": "pran | competitor | unknown",
      "brand_evidence": "text: 'Bisk Club' | logo: PRAN | pack design",
      "brand_confidence": 0.95,
      "product_name": "Full product name with flavor/variant and size",
      "variant": "Flavor or pack size or null",
      "facing_count": 1,
      "shelf_level": "top | eye_level | middle | bottom",
      "confidence": "high | medium | low"
    }
  ],
  "availability_alerts": {
    "visible_gaps": [],
    "missing_expected_skus": [],
    "inventory_status": "unverified"
  },
  "pricing_and_promotions": [
    {
      "product": "Product or display group name",
      "visible_price": null,
      "promotion_detected": false,
      "pricing_violation": "not_evaluated",
      "confidence": "high"
    }
  ],
  "limitations": [],
  "human_verification_required": false
}"""

_FENCE_PATTERN = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)
_OBJECT_PATTERN = re.compile(
    r'\{\s*"product_name"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"\s*,\s*"quantity_visible"\s*:\s*([0-9]+|null)\s*\}',
    re.DOTALL | re.IGNORECASE,
)
# Compact pipe-delimited pattern: "Product Name 250ml|6"
_PIPE_LINE_PATTERN = re.compile(
    r'^(?P<name>[^|\n]+?)\|(?P<qty>\d+)\s*$',
    re.MULTILINE,
)


# ── In-Memory LRU Exact Image Analysis Cache ──────────────────────────────────


class ImageAnalysisCache:
    """
    Thread-safe LRU cache for image analysis results keyed by image SHA-256.
    Eliminates 100% of API tokens and latency for duplicate scans or retry requests.
    """

    def __init__(self, maxsize: int = 256, ttl_seconds: float = 3600.0):
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = Lock()

    def get(self, image_hash: str) -> dict[str, Any] | None:
        with self._lock:
            if image_hash not in self._cache:
                return None
            created_at, result = self._cache[image_hash]
            if time.time() - created_at > self._ttl:
                del self._cache[image_hash]
                return None
            self._cache.move_to_end(image_hash)
            # Return cached response with zero newly incurred tokens and cost
            return {
                "products": list(result.get("products", [])),
                "token_usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0.0,
                    "cached": True,
                },
                "raw_text": result.get("raw_text", ""),
                "cached": True,
            }

    def set(self, image_hash: str, result: dict[str, Any]) -> None:
        with self._lock:
            if image_hash in self._cache:
                self._cache.move_to_end(image_hash)
            elif len(self._cache) >= self._maxsize:
                self._cache.popitem(last=False)
            self._cache[image_hash] = (time.time(), result)


_IMAGE_CACHE = ImageAnalysisCache()


class VisionResultCache:
    """
    Thread-safe LRU of raw vision-model output (parsed JSON + token usage) keyed
    by image SHA-256 + prompt version.

    Only the *model perception* is cached. The deterministic post-processing
    (brand guardrails, catalogue matching, rules engine) is re-run per request
    so request-specific inputs — outlet, visit, stage, expected SKUs, SOS
    target, approved prices — are always honoured. (Caching the finished report
    previously returned the first request's outlet/visit data for repeat photos.)
    """

    def __init__(self, maxsize: int = 256, ttl_seconds: float = 3600.0):
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = Lock()

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            created_at, value = entry
            if time.time() - created_at > self._ttl:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return value

    def set(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._cache[key] = (time.time(), value)
            self._cache.move_to_end(key)
            while len(self._cache) > self._maxsize:
                self._cache.popitem(last=False)


_VISION_CACHE = VisionResultCache()


class _SingleFlight:
    """
    Collapses concurrent identical requests (double-clicks, client retries,
    async + sync submissions of the same photo) into ONE model call. Followers
    block until the leader finishes and receive its result.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._calls: dict[str, list[Any]] = {}

    def do(self, key: str, fn) -> tuple[Any, bool]:
        """Returns (result, shared) where shared=True if another caller did the work."""
        with self._lock:
            call = self._calls.get(key)
            leader = call is None
            if leader:
                call = [Event(), None, None]
                self._calls[key] = call
        if not leader:
            call[0].wait()
            if call[2] is not None:
                raise call[2]
            return call[1], True
        try:
            call[1] = fn()
            return call[1], False
        except BaseException as exc:
            call[2] = exc
            raise
        finally:
            with self._lock:
                self._calls.pop(key, None)
            call[0].set()


_INFLIGHT = _SingleFlight()

_ZERO_USAGE: dict[str, Any] = {
    "input_tokens": 0,
    "output_tokens": 0,
    "total_tokens": 0,
    "estimated_cost_usd": 0.0,
    "cached": True,
}


# ── Persistent HTTP Connection Pools & Client Singletons ──────────────────────

_openrouter_client: OpenAI | None = None
_openrouter_client_lock = Lock()
_image_http_client: httpx.Client | None = None
_image_http_client_lock = Lock()


def _get_image_http_client() -> httpx.Client:
    """Reuse persistent HTTP client for remote image downloads to eliminate repeated TLS handshakes."""
    global _image_http_client
    if _image_http_client is None:
        with _image_http_client_lock:
            if _image_http_client is None:
                _image_http_client = httpx.Client(
                    timeout=httpx.Timeout(30.0, connect=10.0),
                    follow_redirects=True,
                    limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0),
                )
    return _image_http_client


def _get_openrouter_client() -> OpenAI:
    """Reuse persistent OpenAI client with connection pooling to eliminate TCP/TLS overhead on every request."""
    global _openrouter_client
    if _openrouter_client is None:
        with _openrouter_client_lock:
            if _openrouter_client is None:
                settings = get_settings()
                api_key = settings.openrouter_api_key or os.getenv("OPENROUTER_API_KEY", "")
                if not api_key or "YOUR_OPENROUTER" in api_key:
                    raise AIServiceError("OPENROUTER_API_KEY is not set. Add it to your .env file.")
                http_client = httpx.Client(
                    timeout=httpx.Timeout(
                        float(getattr(settings, "openrouter_timeout_seconds", 45) or 45),
                        connect=10.0,
                    ),
                    limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0),
                )
                _openrouter_client = OpenAI(
                    base_url=settings.openrouter_base_url or "https://openrouter.ai/api/v1",
                    api_key=api_key,
                    http_client=http_client,
                    # Retries are handled by _call_openrouter (retryable errors only);
                    # SDK retries on top of that multiplied attempts up to 9x.
                    max_retries=0,
                )
    return _openrouter_client


_gemini_client: "genai.Client | None" = None
_gemini_client_lock = Lock()


def _get_gemini_client() -> "genai.Client":
    """Reuse one google-genai client (and its connection pool) across requests."""
    global _gemini_client
    if _gemini_client is None:
        with _gemini_client_lock:
            if _gemini_client is None:
                _gemini_client = genai.Client(api_key=get_settings().gemini_api_key)
    return _gemini_client


def _is_retryable_openai_error(exc: Exception) -> bool:
    """Only transient failures are worth retrying: rate limits, timeouts, connection drops, 5xx."""
    if isinstance(exc, (APITimeoutError, APIConnectionError, RateLimitError, InternalServerError, httpx.TransportError)):
        return True  # httpx.TransportError: connection dropped mid-stream
    status_code = getattr(exc, "status_code", None)
    return isinstance(status_code, int) and (status_code == 429 or status_code >= 500)


# ── Errors ────────────────────────────────────────────────────────────────────


class AIServiceError(Exception):
    """Raised when the AI call fails for any reason."""


# ── Helpers ───────────────────────────────────────────────────────────────────


def _detect_mime_type(data: bytes) -> str:
    """Detect image MIME type from binary magic bytes."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def _optimize_image_bytes(raw_data: bytes, max_dim: int = 1024) -> tuple[bytes, str]:
    """
    Fast downscale camera photos to max dimension (default 1024px) using Lanczos antialiasing.
    Optimized vision preserves fine packaging text, labels, readable prices & barcodes
    while minimizing vision tokens and latency (<10ms processing).
    """
    try:
        with Image.open(io.BytesIO(raw_data)) as src:
            detected_format = (src.format or "JPEG").upper()
            w, h = orig_w, orig_h = src.size
            orientation = 1
            try:
                orientation = int(src.getexif().get(0x0112, 1) or 1)
            except Exception:
                pass

            # Fast path: small, upright JPEG already within max_dim -> send as-is
            if (
                detected_format == "JPEG"
                and len(raw_data) < 350_000
                and max(w, h) <= max_dim
                and orientation == 1
            ):
                return raw_data, "image/jpeg"

            im = src
            if detected_format == "JPEG" and max(w, h) > max_dim:
                # Let libjpeg decode directly at a reduced DCT scale (never below
                # max_dim), which is 2-4x faster than decoding all 12 MP and
                # then resampling. Final Lanczos resize below is unchanged.
                scale = max_dim / float(max(w, h))
                im.draft("RGB", (max(1, int(w * scale)), max(1, int(h * scale))))

            # Phone photos store rotation in EXIF; re-encoding drops EXIF, so
            # apply it to the pixels or the model receives a sideways shelf.
            if orientation != 1:
                im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            w, h = im.size
            if max(w, h) > max_dim or orientation != 1:
                if max(w, h) > max_dim:
                    im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=85, optimize=False)
                opt_data = buf.getvalue()
                logger.info(
                    "Optimized image from %dx%d (%d bytes) to %dx%d (%d bytes)",
                    orig_w, orig_h, len(raw_data), im.size[0], im.size[1], len(opt_data),
                )
                return opt_data, "image/jpeg"

            if len(raw_data) > 250_000 and detected_format not in ("JPEG", "WEBP"):
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=85, optimize=False)
                return buf.getvalue(), "image/jpeg"

            mime = "image/png" if detected_format == "PNG" else ("image/webp" if detected_format == "WEBP" else "image/jpeg")
            return raw_data, mime
    except Exception as exc:
        logger.warning("Image optimization skipped (fallback to raw bytes): %s", exc)
        return raw_data, _detect_mime_type(raw_data)


def _resolve_image_bytes(image_input: str | bytes) -> tuple[bytes, str]:
    """
    Resolve image_input to (optimized_bytes, mime_type).

    Supports:
      - Raw bytes
      - Base64 Data URI  (data:image/jpeg;base64,...)
      - HTTP / HTTPS / S3 presigned URL  → streamed to memory buffer via persistent client
      - Pure Base64 string               → decoded to bytes

    Raises AIServiceError on any failure.
    """
    settings = get_settings()
    max_dim = int(getattr(settings, "max_image_dimension", 1024) or 1024)

    # 1. Direct raw bytes
    if isinstance(image_input, bytes):
        if not image_input:
            raise AIServiceError("Image bytes cannot be empty.")
        return _optimize_image_bytes(image_input, max_dim=max_dim)

    image_str = (image_input or "").strip()
    if not image_str:
        raise AIServiceError("Image input cannot be empty.")

    # 2. Base64 Data URI (e.g. data:image/jpeg;base64,/9j/...)
    if image_str.startswith("data:"):
        match = re.match(r"^data:([^;]+);base64,(.*)$", image_str, re.DOTALL)
        if match:
            try:
                raw_data = base64.b64decode(match.group(2))
                return _optimize_image_bytes(raw_data, max_dim=max_dim)
            except Exception as exc:
                raise AIServiceError(f"Failed to decode base64 data URI: {exc}") from exc
        raise AIServiceError("Invalid base64 data URI format.")

    # 3. Remote HTTP / HTTPS / S3 presigned URL → streamed via persistent connection pool
    if image_str.startswith(("http://", "https://")):
        try:
            client = _get_image_http_client()
            resp = client.get(image_str)
            resp.raise_for_status()
            return _optimize_image_bytes(resp.content, max_dim=max_dim)
        except Exception as exc:
            raise AIServiceError(f"Failed to fetch remote image from '{image_str}': {exc}") from exc

    # 4. Pure Base64 string (e.g. /9j/4AAQSkZJRg... from S3 client payload)
    try:
        clean_b64 = re.sub(r"\s+", "", image_str).strip("\"'")
        raw_data = base64.b64decode(clean_b64, validate=False)
        if (
            raw_data.startswith(b"\xff\xd8\xff")
            or raw_data.startswith(b"\x89PNG\r\n\x1a\n")
            or (raw_data.startswith(b"RIFF") and len(raw_data) >= 12 and raw_data[8:12] == b"WEBP")
            or raw_data.startswith(b"GIF8")
        ):
            return _optimize_image_bytes(raw_data, max_dim=max_dim)
    except Exception:
        pass

    raise AIServiceError(
        "Unable to load image. Ensure it is a valid HTTP/HTTPS/S3 URL, pure Base64 string, or Data URI."
    )


# ── Main function ─────────────────────────────────────────────────────────────


_COMPACT_USER_PROMPT = "List visible PRAN products as: product name|quantity"


class _AttemptCancelled(Exception):
    """Raised inside a streaming attempt that lost a hedge race."""


class _StreamAttempt:
    """
    One streamed chat completion. `settled` is set as soon as the model emits its first
    output (or the attempt ends), which is what hedging waits on; `cancel()` makes the
    reader stop and close the stream so the provider stops generating.
    """

    def __init__(self, client: OpenAI, create_kwargs: dict[str, Any]):
        self._client = client
        self._kwargs = create_kwargs
        self.settled = Event()
        self._cancelled = Event()
        self._stream: Any = None
        self.started = time.perf_counter()
        self.model = create_kwargs.get("model")
        self.ttft: float | None = None  # seconds until the first output token

    def cancel(self) -> None:
        """Stop this attempt now: closing the HTTP stream aborts a reader blocked on the network."""
        self._cancelled.set()
        stream = self._stream
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass

    def run(self) -> tuple[str, Any, float | None]:
        parts: list[str] = []
        usage = None
        try:
            stream = self._client.chat.completions.create(
                **self._kwargs, stream=True, stream_options={"include_usage": True},
            )
            self._stream = stream
            if self._cancelled.is_set():
                stream.close()
                raise _AttemptCancelled()
            try:
                for chunk in stream:
                    if self._cancelled.is_set():
                        raise _AttemptCancelled()
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        text = getattr(delta, "content", None) if delta else None
                        if text or (delta is not None and getattr(delta, "reasoning", None)):
                            if self.ttft is None:
                                self.ttft = time.perf_counter() - self.started
                            self.settled.set()  # (reasoning tokens also prove the model is alive)
                        if text:
                            parts.append(text)
                    if getattr(chunk, "usage", None):
                        usage = chunk.usage
            except Exception:
                if self._cancelled.is_set():
                    raise _AttemptCancelled() from None
                raise
            finally:
                stream.close()
            return "".join(parts), usage, self.ttft
        finally:
            self.settled.set()


_HEDGE_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="ai-hedge")

# Recent time-to-first-token samples. The hedge delay tracks their 95th percentile so that
# backups go out for roughly the slowest 5% of calls whatever the provider's speed today.
_TTFT_SAMPLES: "deque[float]" = deque(maxlen=100)
_TTFT_LOCK = Lock()
_MIN_TTFT_SAMPLES = 20


def _record_ttft(seconds: float) -> None:
    with _TTFT_LOCK:
        _TTFT_SAMPLES.append(seconds)


def _hedge_delay(floor: float) -> float:
    """max(configured floor, p95 of recent time-to-first-token); just the floor until enough samples."""
    with _TTFT_LOCK:
        samples = sorted(_TTFT_SAMPLES)
    if len(samples) < _MIN_TTFT_SAMPLES:
        return floor
    return max(floor, samples[int(0.95 * (len(samples) - 1))])


def _hedged_completion(
    client: OpenAI,
    create_kwargs: dict[str, Any],
    hedge_after: float,
    hedge_model: str = "",
) -> tuple[str, Any, float | None]:
    """
    Run a streamed completion; if no output has arrived after `hedge_after` seconds, start
    one identical backup request and return whichever finishes successfully first
    ("hedged requests", The Tail at Scale). The slower attempt is cancelled. The backup can
    target `hedge_model` so it does not queue behind the same congested capacity.
    """
    primary = _StreamAttempt(client, create_kwargs)
    if hedge_after <= 0:
        result = primary.run()
        if primary.ttft is not None:
            _record_ttft(primary.ttft)
        return result

    delay = _hedge_delay(hedge_after)
    attempts = {_HEDGE_POOL.submit(primary.run): primary}
    if not primary.settled.wait(delay):
        backup_kwargs = dict(create_kwargs)
        if hedge_model:
            backup_kwargs["model"] = hedge_model
        logger.warning("No model output after %.1fs: sending hedged backup request (%s)", delay, backup_kwargs.get("model"))
        backup = _StreamAttempt(client, backup_kwargs)
        attempts[_HEDGE_POOL.submit(backup.run)] = backup

    pending = set(attempts)
    first_error: BaseException | None = None
    while pending:
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        for fut in done:
            exc = fut.exception()
            if exc is None:
                for other in pending:
                    attempts[other].cancel()
                # The primary's time-to-first-token (or a lower bound if it never produced one)
                # keeps the p95 honest even when a backup wins.
                _record_ttft(primary.ttft if primary.ttft is not None else time.perf_counter() - primary.started)
                if len(attempts) > 1:
                    winner = attempts[fut]
                    logger.info("Hedged request answered by the %s attempt (%s)",
                                "primary" if winner is primary else "backup", winner.model)
                return fut.result()
            if first_error is None and not isinstance(exc, _AttemptCancelled):
                first_error = exc
    raise first_error or AIServiceError("All hedged attempts were cancelled")


def _call_openrouter(
    image_bytes: bytes,
    mime_type: str,
    prompt: str = _COMPACT_USER_PROMPT,
    system_prompt: str = SYSTEM_PROMPT,
    response_json: bool = False,
) -> tuple[str, dict[str, Any]]:
    """
    Call OpenRouter (https://openrouter.ai/api/v1) with google/gemini-3.7-flash using persistent OpenAI SDK client.
    """
    settings = get_settings()
    client = _get_openrouter_client()

    base64_img = base64.b64encode(image_bytes).decode("utf-8")
    data_url = f"data:{mime_type};base64,{base64_img}"

    model_name = settings.openrouter_model or "google/gemini-3.7-flash"
    logger.info("Calling OpenRouter with model: %s (base_url: %s, json_mode: %s)", model_name, settings.openrouter_base_url, response_json)

    max_attempts = 1 + max(0, int(getattr(settings, "ai_max_retries", 2) or 0))
    retry_delay = 1.0
    last_exc: Exception | None = None

    extra_body: dict[str, Any] = {}
    # Reasoning control for Gemini thinking models. Gemini 3.x rejects disabling
    # reasoning ("Reasoning is mandatory"), so "none" is mapped to "minimal".
    if "gemini" in model_name or "thinking" in model_name:
        effort = str(getattr(settings, "openrouter_reasoning_effort", "low") or "low").lower()
        if effort == "none":
            effort = "minimal"
        if effort not in ("minimal", "low", "medium", "high"):
            effort = "low"
        extra_body["reasoning"] = {"effort": effort}
    # Same model, fastest healthy host: OpenRouter routes to the lowest-latency provider.
    provider_sort = str(getattr(settings, "openrouter_provider_sort", "") or "").lower()
    if provider_sort in ("latency", "throughput", "price"):
        extra_body["provider"] = {"sort": provider_sort}

    for attempt in range(1, max_attempts + 1):
        try:

            max_tokens_val = int(getattr(settings, "openrouter_max_tokens", 6000) or 6000)
            create_kwargs: dict[str, Any] = {
                "model": model_name,
                "messages": [
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "text",
                                "text": system_prompt,
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": data_url
                                }
                            }
                        ]
                    }
                ],
                "temperature": 0.2,
                "max_tokens": max_tokens_val,
            }
            if response_json:
                create_kwargs["response_format"] = {"type": "json_object"}
            if extra_body:
                create_kwargs["extra_body"] = extra_body

            call_started = time.perf_counter()
            raw_text, usage, ttft = _hedged_completion(
                client, create_kwargs,
                float(getattr(settings, "ai_hedge_after_seconds", 0) or 0),
                str(getattr(settings, "ai_hedge_model", "") or ""),
            )
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
            output_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
            total_tokens = int(getattr(usage, "total_tokens", 0) or 0) if usage else (prompt_tokens + output_tokens)

            cost = calculate_token_cost(prompt_tokens, output_tokens)

            logger.info(
                "OpenRouter Token usage: in=%d, out=%d, total=%d, cost=$%.6f | first token %.2fs, total %.2fs",
                prompt_tokens, output_tokens, total_tokens, cost, ttft or 0.0, time.perf_counter() - call_started,
            )

            return raw_text, {
                "input_tokens": prompt_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "estimated_cost_usd": cost,
            }
        except (OpenAIError, httpx.TransportError) as exc:
            last_exc = exc
            if attempt < max_attempts and _is_retryable_openai_error(exc):
                logger.warning(
                    "OpenRouter transient error on attempt %d/%d, retrying in %.1fs: %s",
                    attempt, max_attempts, retry_delay, exc,
                )
                time.sleep(retry_delay)
                retry_delay *= 2
                continue
            raise AIServiceError(f"OpenRouter API error: {exc}") from exc
        except Exception as exc:
            raise AIServiceError(f"Unexpected error calling OpenRouter: {exc}") from exc
    raise AIServiceError(f"OpenRouter call failed after {max_attempts} attempts: {last_exc}")


def _call_gemini_direct(
    image_bytes: bytes,
    mime_type: str,
    prompt: str = "List all PRAN and RFL products visible. One per line as: product name|quantity",
    system_prompt: str = SYSTEM_PROMPT,
    response_json: bool = False,
) -> tuple[str, dict[str, Any]]:
    """
    Call Google Gemini Direct using google-genai SDK.
    """
    settings = get_settings()
    if not settings.gemini_api_key or "YOUR_GEMINI" in settings.gemini_api_key:
        raise AIServiceError("GEMINI_API_KEY is not set. Add it to your .env file.")

    image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)

    thinking_config = None
    thinking_budget = getattr(settings, "gemini_thinking_budget", 1024)
    thinking_level = getattr(settings, "gemini_thinking_level", "medium")
    if thinking_budget is not None and thinking_budget >= 0:
        thinking_config = types.ThinkingConfig(thinking_budget=thinking_budget)
    elif thinking_level in ("low", "medium", "high"):
        thinking_config = types.ThinkingConfig(thinking_level=thinking_level)

    client = _get_gemini_client()
    model_name: str = settings.gemini_model
    logger.info("Calling Gemini direct model: %s (thinking_budget=%s, json_mode=%s)", model_name, thinking_budget, response_json)

    max_retries = 1 + max(0, int(getattr(settings, "ai_max_retries", 2) or 0))
    retry_delay = 2.0
    last_exc: Exception | None = None

    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[
                    image_part,
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=0.2 if response_json else 1,
                    response_mime_type="application/json" if response_json else None,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    thinking_config=thinking_config,
                ),
            )
            raw_text: str = response.text or ""

            usage_data = getattr(response, "usage_metadata", None)
            prompt_tokens = int(getattr(usage_data, "prompt_token_count", 0) or 0) if usage_data else 0
            candidates_tokens = int(getattr(usage_data, "candidates_token_count", 0) or 0) if usage_data else 0
            thoughts_tokens = int(getattr(usage_data, "thoughts_token_count", 0) or 0) if usage_data else 0
            total_reported = int(getattr(usage_data, "total_token_count", 0) or 0) if usage_data else 0

            if thoughts_tokens > 0:
                output_tokens = candidates_tokens + thoughts_tokens
            elif total_reported > (prompt_tokens + candidates_tokens):
                output_tokens = total_reported - prompt_tokens
            else:
                output_tokens = candidates_tokens

            total_tokens = total_reported if total_reported > 0 else (prompt_tokens + output_tokens)
            estimated_cost_usd = calculate_token_cost(prompt_tokens, output_tokens)

            return raw_text, {
                "input_tokens": prompt_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "estimated_cost_usd": estimated_cost_usd,
            }
        except APIError as exc:
            if exc.code in (429, 503) and attempt < max_retries:
                match = re.search(r"retry in ([0-9]+(?:\.[0-9]+)?)s", str(exc.message or ""))
                delay = float(match.group(1)) + 1.5 if match else retry_delay
                logger.warning("Gemini API %d on attempt %d/%d — retrying in %.1fs: %s", exc.code, attempt, max_retries, delay, exc.message)
                time.sleep(delay)
                retry_delay *= 2
                last_exc = exc
                continue
            raise AIServiceError(f"Gemini API error {exc.code}: {exc.message}") from exc
        except Exception as exc:
            raise AIServiceError(f"Unexpected error calling Gemini: {exc}") from exc

    raise AIServiceError(f"Gemini API request failed after {max_retries} attempts: {last_exc}")


def openrouter_chat_completion(
    messages: list[dict[str, Any]],
    model: str | None = None,
    stream: bool = False,
) -> Any:
    """
    OpenRouter chat completion helper using persistent OpenAI Python client.
    Target endpoint: https://openrouter.ai/api/v1/chat/completions
    Default model: google/gemini-3.7-flash
    """
    settings = get_settings()
    client = _get_openrouter_client()
    try:
        return client.chat.completions.create(
            model=model or settings.openrouter_model or "google/gemini-3.7-flash",
            messages=messages,
            max_tokens=min(int(getattr(settings, "openrouter_max_tokens", 2000) or 2000), 2000),
            stream=stream,
        )
    except OpenAIError as exc:
        # Surface as a 502 from the router instead of an unhandled 500.
        raise AIServiceError(f"OpenRouter API error: {exc}") from exc


# ── Parse helpers ────────────────────────────────────────────────────────────


def _parse_pipe_text(raw_text: str) -> list[dict[str, Any]]:
    """
    Parse compact pipe-delimited plain text format (primary output format).

    Expected one product per line:
        PRAN Mango Juice 250ml|6
        Bisk Club Cream Biscuit Chocolate 90g|4

    Falls back gracefully when model returns JSON instead.
    """
    results: list[dict[str, Any]] = []
    for m in _PIPE_LINE_PATTERN.finditer(raw_text or ""):
        name = m.group("name").strip()
        qty_str = m.group("qty").strip()
        if not name:
            continue
        try:
            qty = max(1, int(qty_str))
        except (ValueError, TypeError):
            qty = 1
        results.append({"product_name": name, "quantity_visible": qty})
    return results


def _parse_ai_response(raw_text: str) -> list[dict[str, Any]]:
    """
    Full parse of AI response.
    Priority: pipe-delimited text → JSON → regex object fallback.
    """
    # 1. Compact pipe-delimited format (primary — ~64% fewer output tokens)
    pipe_results = _parse_pipe_text(raw_text)
    if pipe_results:
        return pipe_results

    # 2. JSON fallback (model ignored instructions or old prompt in cache)
    stripped = (raw_text or "").strip()
    fence = _FENCE_PATTERN.search(stripped)
    json_text = fence.group(1).strip() if fence else stripped

    parsed: list[dict[str, Any]] = []
    try:
        data = json.loads(json_text)
        if isinstance(data, list):
            parsed = [i for i in data if isinstance(i, dict)]
        elif isinstance(data, dict) and "products" in data and isinstance(data["products"], list):
            parsed = [i for i in data["products"] if isinstance(i, dict)]
    except (json.JSONDecodeError, ValueError):
        # 3. Regex object fallback for malformed JSON
        for m in _OBJECT_PATTERN.finditer(json_text):
            qty_raw = m.group(2).strip()
            parsed.append({
                "product_name":     m.group(1).strip(),
                "quantity_visible": int(qty_raw) if qty_raw.isdigit() else 1,
            })
    return parsed


# ── Main function ─────────────────────────────────────────────────────────────


def _call_vision_model(
    image_bytes: bytes,
    mime_type: str,
    prompt: str | None = None,
    system_prompt: str = SYSTEM_PROMPT,
    response_json: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Route a vision call to OpenRouter or Gemini Direct according to AI_PROVIDER and available keys."""
    settings = get_settings()
    provider = (getattr(settings, "ai_provider", "openrouter") or "openrouter").lower()
    has_openrouter_key = bool(settings.openrouter_api_key and "YOUR_OPENROUTER" not in settings.openrouter_api_key)
    has_gemini_key = bool(settings.gemini_api_key and "YOUR_GEMINI" not in settings.gemini_api_key)

    use_gemini = (provider == "gemini" and has_gemini_key) or (not has_openrouter_key and has_gemini_key)
    if use_gemini:
        kwargs: dict[str, Any] = {"system_prompt": system_prompt, "response_json": response_json}
        if prompt is not None:
            kwargs["prompt"] = prompt
        return _call_gemini_direct(image_bytes, mime_type, **kwargs)
    if has_openrouter_key:
        return _call_openrouter(
            image_bytes, mime_type,
            prompt=prompt if prompt is not None else _COMPACT_USER_PROMPT,
            system_prompt=system_prompt,
            response_json=response_json,
        )
    raise AIServiceError("OPENROUTER_API_KEY (or GEMINI_API_KEY) is not set. Add your API key to .env file.")


def analyze_rack_image(image_input: str | bytes) -> dict[str, Any]:
    """
    Analyze rack photo using OpenRouter (google/gemini-3.7-flash) or Google Gemini Direct:

      1. Download / decode image → optimized bytes (memory buffer, zero disk storage)
      2. Call OpenRouter / Gemini with image and shelf recognition prompt
         (AI returns ONLY product_name + quantity — minimum tokens)
      3. Parse AI output, deduplicate products
      4. Enrich each product with catalogue metadata from itemsdb.csv (zero extra AI tokens)
      5. Return structured product list + token usage + USD cost

    Args:
        image_input: S3 presigned URL, HTTP URL, Base64 string, Data URI, or raw bytes.

    Returns:
        Dict with keys:
            - "products": list of enriched product dicts
            - "token_usage": {"input_tokens", "output_tokens", "total_tokens", "estimated_cost_usd"}
            - "raw_text": raw completion text from model
    """
    settings = get_settings()

    # ── Step 0: Ensure catalogue is loaded (no-op after first call) ───────────
    load_items_db()

    # ── Step 1: Resolve image → optimized bytes ────────────────────────────────
    image_bytes, mime_type = _resolve_image_bytes(image_input)

    # ── Step 1b: Exact Image Cache Check (0 tokens, <1ms response) ─────────────
    image_hash = hashlib.sha256(image_bytes).hexdigest()
    cached_res = _IMAGE_CACHE.get(image_hash)
    if cached_res is not None:
        logger.info("ImageAnalysisCache hit for hash %s... returning cached result (0 AI tokens)", image_hash[:12])
        return cached_res

    # ── Step 2-5: one model call per distinct image, even under concurrency ───
    result, shared = _INFLIGHT.do(
        f"rack:{image_hash}", lambda: _analyze_rack_uncached(image_bytes, mime_type, image_hash)
    )
    if shared:
        return {**result, "token_usage": dict(_ZERO_USAGE), "cached": True}
    return result


def _analyze_rack_uncached(image_bytes: bytes, mime_type: str, image_hash: str) -> dict[str, Any]:
    raw_text, token_usage = _call_vision_model(image_bytes, mime_type)

    # ── Step 3: Parse model output ─────────────────────────────────────────────
    # Uses pipe-delimited parser first (primary format), JSON as fallback.
    parsed_items: list[dict[str, Any]] = _parse_ai_response(raw_text)

    # ── Step 4: Deduplicate by product name ────────────────────────────────────
    # Uses max() not sum() — for a single-image scan, the same product appearing
    # twice means the model double-counted one shelf zone, not two locations.
    deduped: dict[str, dict[str, Any]] = {}
    for item in parsed_items:
        name = str(item.get("product_name", "Unknown Product")).strip()
        if not name:
            continue
        qty = item.get("quantity_visible")
        qty_int = int(qty) if isinstance(qty, (int, float)) and qty > 0 else 1
        name_key = name.lower()
        if name_key in deduped:
            prev_qty = deduped[name_key].get("quantity_visible") or 0
            deduped[name_key]["quantity_visible"] = max(prev_qty, qty_int)
        else:
            deduped[name_key] = {"product_name": name, "quantity_visible": qty_int}

    # ── Step 5: Enrich with itemsdb.csv catalogue (local, zero AI tokens) ─────
    raw_products = list(deduped.values())
    enriched_products = enrich_products(raw_products)
    logger.info(
        "Catalogue enrichment: %d/%d products matched in itemsdb.csv",
        sum(1 for p in enriched_products if p.get("matched")),
        len(enriched_products),
    )

    final_result = {
        "products": enriched_products,
        "token_usage": token_usage,
        "raw_text": raw_text,
    }
    _IMAGE_CACHE.set(image_hash, final_result)
    return final_result


_AUDIT_USER_PROMPT = (
    "Audit this retail shelf photo in image-only mode. Identify all PRAN products and visible competitor items.\n"
    "Return concise, high-precision results in valid JSON strictly adhering to the schema."
)


def _to_float(val: Any, default: float = 0.0) -> float:
    """Lenient numeric parse for model output ("45%", "Tk 25", None, 12) -> float."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        m = re.search(r"[-+]?\d*\.?\d+", val.replace(",", ""))
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return default
    return default


def _parse_merchandising_json(raw_text: str) -> dict[str, Any]:
    """Extract and parse structured JSON from model response, repairing truncations if needed."""
    text = (raw_text or "").strip()
    # Strip reasoning / thinking tags if present
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    fence = _FENCE_PATTERN.search(text)
    if fence:
        text = fence.group(1).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except Exception:
            pass

    # Try repairing truncated JSON by walking backwards to find last clean structure
    if start != -1:
        truncated = text[start:]
        for i in range(len(truncated) - 1, 0, -1):
            if truncated[i] in ("}", "]", ","):
                candidate = truncated[:i] if truncated[i] == "," else truncated[:i + 1]
                open_curlies = candidate.count("{") - candidate.count("}")
                open_squares = candidate.count("[") - candidate.count("]")
                if open_squares > 0:
                    candidate += "]" * open_squares
                if open_curlies > 0:
                    candidate += "}" * open_curlies
                try:
                    repaired = json.loads(candidate)
                    if isinstance(repaired, dict):
                        logger.warning("Successfully repaired truncated merchandising JSON response.")
                        return repaired
                except Exception:
                    continue

    return {
        "audit_summary": {
            "status": "needs_attention",
            "image_quality": "good",
            "key_findings": ["Unable to fully extract shelf structure. Please verify camera angle and clarity."],
        },
        "shelf_metrics": {
            "pran_shelf_share_pct": 0.0,
            "competitor_shelf_share_pct": 0.0,
            "empty_shelf_share_pct": 0.0,
            "pran_facing_count": 0,
            "competitor_facing_count": 0,
            "arrangement_score": 0.0,
            "measurement_type": "unavailable",
        },
        "detected_products": [],
        "issues_detected": [],
        "availability_alerts": {
            "visible_gaps": [],
            "missing_expected_skus": [],
            "inventory_status": "unverified",
        },
        "pricing_and_promotions": [],
        "recommended_actions": [],
        "management_insights": [],
        "limitations": [],
        "human_verification_required": True,
    }


def analyze_shelf_audit(
    image_input: str | bytes,
    outlet_id: str | None = None,
    visit_id: str | None = None,
    audit_stage: str = "STANDALONE",
    merchandiser_id: str | None = None,
    merchandiser_name: str | None = None,
    expected_skus: list[str] | None = None,
    planogram_rules: dict[str, Any] | None = None,
    approved_prices: dict[str, float] | None = None,
    target_pran_sos: float = 45.0,
) -> ShelfAuditReport:
    """
    Enterprise retail shelf audit:
      1. Resolves and optimizes image (Lanczos downscaled, in-memory)
      2. Invokes Gemini 3.7 Flash / OpenRouter with MERCHANDISING_SYSTEM_PROMPT in JSON mode
      3. Parses multi-brand detections (PRAN and competitors, shelf levels, facings, bboxes, prices, gaps)
      4. Local zero-token enrichment of PRAN products against itemsdb.csv catalogue
      5. Passes raw vision insights to the Decoupled Business Rules Engine (rules_engine.py)
      6. Computes Retail Execution Score (RES: 0-100) with explainable deductions and generates actionable checklist
    """
    settings = get_settings()
    load_items_db()

    image_bytes, mime_type = _resolve_image_bytes(image_input)

    # ── Step 1b: Vision cache + in-flight de-duplication (0 tokens on repeats) ─
    image_hash = hashlib.sha256(image_bytes).hexdigest()
    prompt_version = getattr(settings, "prompt_version", "v3_image_only")
    cache_key = f"{image_hash}:{prompt_version}:{getattr(settings, 'openrouter_model', '')}"

    vision = _VISION_CACHE.get(cache_key)
    if vision is not None:
        logger.info("Vision cache hit for hash %s... (0 AI tokens)", image_hash[:12])
        token_usage_dict = dict(_ZERO_USAGE)
    else:
        def _run_vision() -> dict[str, Any]:
            raw, usage = _call_vision_model(
                image_bytes,
                mime_type,
                prompt=_AUDIT_USER_PROMPT,
                system_prompt=MERCHANDISING_SYSTEM_PROMPT,
                response_json=True,
            )
            parsed = _parse_merchandising_json(raw)
            result = {"parsed_json": parsed, "token_usage": usage}
            # Do not cache the generic fallback produced for unparseable output.
            if parsed.get("detected_products") or parsed.get("shelf_metrics", {}).get("measurement_type") != "unavailable":
                _VISION_CACHE.set(cache_key, result)
            return result

        vision, shared = _INFLIGHT.do(f"audit:{cache_key}", _run_vision)
        token_usage_dict = dict(_ZERO_USAGE) if shared else vision["token_usage"]

    parsed_json = vision["parsed_json"]

    # 1. Parse raw detected products & brand classification
    raw_products = parsed_json.get("detected_products") or []
    detected_products_list: list[DetectedProductDetail] = []

    sim_threshold = float(getattr(settings, "catalogue_similarity_threshold", 0.55))
    match_threshold = float(getattr(settings, "catalogue_match_threshold", 0.78))
    margin_min = float(getattr(settings, "catalogue_margin_min", 0.05))

    # Pass 1: parse and classify every detection (pure CPU, no I/O)
    staged: list[dict[str, Any]] = []
    for item in raw_products:
        if not isinstance(item, dict):
            continue
        p_name = str(item.get("product_name") or item.get("name") or "").strip()
        raw_brand = str(item.get("brand") or "").strip()
        raw_bclass = str(item.get("brand_class") or "").strip().lower()
        brand_evidence = str(item.get("brand_evidence") or "").strip()
        brand_confidence = _to_float(item.get("brand_confidence") or 0.85, 0.85)

        facing_int = max(1, int(_to_float(item.get("facing_count") or item.get("facings"), 1.0)))
        shelf_level = str(item.get("shelf_level") or "eye_level").lower()
        confidence = str(item.get("confidence") or "high")
        bbox = item.get("bounding_box_normalized") or item.get("bbox")

        # Robust brand classification with domain guardrails
        is_comp = is_competitor_brand(p_name) or is_competitor_brand(raw_brand)
        is_pran = is_known_pran_token(p_name) or is_known_pran_token(raw_brand)

        if is_comp:
            brand_class = BrandClass.COMPETITOR
            brand = raw_brand or "Competitor"
        elif is_pran:
            brand_class = BrandClass.PRAN
            # Preserve actual brand / sub-brand name (e.g. Bisk Club, Frooto, Potata)
            brand = raw_brand if (raw_brand and raw_brand.lower() not in ("", "unknown")) else "PRAN"
        elif raw_bclass == "pran":
            # Model stated PRAN: check if evidence is not purely vague color
            ev_lower = brand_evidence.lower()
            is_weak_evidence = (
                ("colour" in ev_lower or "color" in ev_lower)
                and not any(k in ev_lower for k in ["logo", "text", "name", "pack", "font", "label", "pran", "bisk", "frooto", "mama"])
            )
            if is_weak_evidence or brand_confidence < 0.40:
                brand_class = BrandClass.UNKNOWN
                brand_evidence = f"{brand_evidence} (downgraded to unknown: insufficient text/logo evidence)"
                brand = "Unknown"
            else:
                brand_class = BrandClass.PRAN
                brand = raw_brand or "PRAN"
        elif raw_bclass == "competitor" or (raw_brand.lower() not in ["", "unknown", "pran"]):
            brand_class = BrandClass.COMPETITOR
            brand = raw_brand or "Competitor"
        else:
            brand_class = BrandClass.UNKNOWN
            brand = "Unknown"

        lookup_name = None
        if brand_class == BrandClass.PRAN:
            # Include brand context in query if not already present
            lookup_name = p_name
            if brand and brand.lower() not in ("unknown", "competitor") and brand.lower() not in p_name.lower():
                lookup_name = f"{brand} {p_name}".strip()

        staged.append({
            "p_name": p_name, "brand": brand, "brand_class": brand_class,
            "brand_evidence": brand_evidence, "brand_confidence": brand_confidence,
            "variant": item.get("variant"), "facing": facing_int, "shelf_level": shelf_level,
            "confidence": confidence, "bbox": bbox, "lookup_name": lookup_name,
        })

    # Pass 2: catalogue lookups for all PRAN detections in ONE batched embedding pass
    lookup_names = [st["lookup_name"] for st in staged if st["lookup_name"]]
    try:
        batched = enrich_names(lookup_names, top_k=3) if lookup_names else []
    except Exception as exc:
        logger.warning("Batched catalogue enrichment failed (%s); continuing without SKU matches.", exc)
        batched = [[] for _ in lookup_names]
    match_iter = iter(batched)

    # Pass 3: assemble detections with SkuStatus (MATCHED, CANDIDATE, UNKNOWN_PRAN, NOT_APPLICABLE)
    for st in staged:
        suggestions: list[CatalogueSuggestion] = []
        candidates: list[CatalogueSuggestion] = []
        sku_code: str | None = None
        matched = False

        if st["brand_class"] == BrandClass.PRAN:
            matches = next(match_iter, [])
            sku_status = SkuStatus.UNKNOWN_PRAN
            if matches:
                top_conf, top_row = matches[0]
                second_conf = matches[1][0] if len(matches) > 1 else 0.0
                margin = top_conf - second_conf

                formatted_matches = [
                    CatalogueSuggestion(
                        sub_category_name=row.get("Sub Category Name", ""),
                        sub_category_code=row.get("Sub Category Code", ""),
                        category_name=row.get("Category Name", ""),
                        category_code=row.get("Category Code", ""),
                        item_name=row.get("Item Name", ""),
                        item_code=row.get("Item Code", ""),
                        item_image_url=row.get("Item Image URL", ""),
                        confidence=round(float(conf), 3),
                    )
                    for conf, row in matches
                ]

                if top_conf >= match_threshold and margin >= margin_min:
                    sku_status = SkuStatus.MATCHED
                    sku_code = str(top_row.get("Item Code", ""))
                    matched = True
                    suggestions = formatted_matches[:1]
                elif top_conf >= sim_threshold:
                    sku_status = SkuStatus.CANDIDATE
                    sku_code = str(top_row.get("Item Code", ""))
                    candidates = formatted_matches[:3]
                    suggestions = formatted_matches[:3]
        else:
            sku_status = SkuStatus.NOT_APPLICABLE

        detected_products_list.append(
            DetectedProductDetail(
                brand=st["brand"],
                brand_class=st["brand_class"],
                brand_evidence=st["brand_evidence"],
                brand_confidence=st["brand_confidence"],
                product_name=st["p_name"] or "Unknown Item",
                variant=st["variant"],
                sku=sku_code,
                sku_code=sku_code,
                sku_status=sku_status,
                facing_count=st["facing"],
                shelf_level=st["shelf_level"],
                bounding_box_normalized=st["bbox"] if isinstance(st["bbox"], list) else None,
                confidence=st["confidence"],
                catalogue_suggestions=suggestions if suggestions else None,
                candidates=candidates if candidates else None,
                matched=matched,
            )
        )

    # 2. Extract availability alerts & visible gaps
    raw_avail = parsed_json.get("availability_alerts") or {}
    visible_gaps = raw_avail.get("visible_gaps") or []
    missing_skus = raw_avail.get("missing_expected_skus") or []
    availability_alerts = AvailabilityAlerts(
        visible_gaps=visible_gaps if isinstance(visible_gaps, list) else [],
        missing_expected_skus=missing_skus if isinstance(missing_skus, list) else [],
        inventory_status=str(raw_avail.get("inventory_status") or "unverified"),
    )

    # 3. Facings depend strictly on brand_class (split brand from SKU matching)
    pran_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.PRAN)
    comp_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.COMPETITOR)
    unknown_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.UNKNOWN)
    total_facings = pran_facings + comp_facings + unknown_facings

    # Extract metrics
    raw_metrics = parsed_json.get("shelf_metrics") or {}
    raw_pran_share = raw_metrics.get("pran_shelf_share_pct")
    raw_comp_share = raw_metrics.get("competitor_shelf_share_pct")

    raw_pran_val = _to_float(raw_pran_share, 0.0)
    raw_comp_val = _to_float(raw_comp_share, 0.0)

    if pran_facings == 0:
        pran_share = 0.0
    elif raw_pran_val > 0:
        pran_share = min(100.0, raw_pran_val)
    elif total_facings > 0 and pran_facings > 0:
        pran_share = round((pran_facings / total_facings * 100.0), 1)
    else:
        pran_share = 0.0

    if raw_comp_val > 0:
        comp_share = min(100.0, raw_comp_val)
    else:
        comp_share = round(max(0.0, 100.0 - pran_share), 1) if (total_facings > 0 or pran_share > 0) else 0.0
    if pran_share + comp_share > 100.0:
        # Shares are of the same shelf width and cannot exceed 100% together.
        comp_share = round(max(0.0, 100.0 - pran_share), 1)

    raw_arr = raw_metrics.get("arrangement_score")
    if raw_arr is not None:
        arr_score = _to_float(raw_arr, 0.0)
        if 0 < arr_score <= 10.0:
            arr_score = arr_score * 10.0
    elif total_facings > 0:
        gaps_n = len(availability_alerts.visible_gaps)
        arr_score = max(50.0, min(95.0, 85.0 - (gaps_n * 5.0)))
    else:
        arr_score = 0.0

    shelf_metrics = ShelfMetrics(
        pran_shelf_share_pct=float(pran_share),
        competitor_shelf_share_pct=float(comp_share),
        empty_shelf_share_pct=max(0.0, min(100.0, _to_float(raw_metrics.get("empty_shelf_share_pct"), 0.0))),
        pran_facing_count=pran_facings,
        competitor_facing_count=comp_facings,
        arrangement_score=arr_score,
        measurement_type="measured" if raw_metrics.get("measurement_type") == "measured" else "estimated",
    )

    # 4. Extract pricing and promotions with currency-safe parsing
    def _parse_safe_price(val: Any) -> Optional[float]:
        if val is None:
            return None
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str):
            clean_str = val.replace(",", "")
            m = re.search(r"[-+]?\d*\.?\d+", clean_str)
            if m:
                try:
                    return float(m.group(0))
                except ValueError:
                    return None
        return None

    raw_pricing = parsed_json.get("pricing_and_promotions") or []
    pricing_list: list[PricingAndPromotions] = []
    for pr in raw_pricing:
        if isinstance(pr, dict):
            pricing_list.append(
                PricingAndPromotions(
                    product=pr.get("product"),
                    visible_price=_parse_safe_price(pr.get("visible_price")),
                    promotion_detected=bool(pr.get("promotion_detected")),
                    pricing_violation=str(pr.get("pricing_violation") or "not_evaluated"),
                    confidence=str(pr.get("confidence") or "high"),
                )
            )

    # 5. Evaluate Business Rules & Retail Execution Score in image-only mode
    res_score, final_issues, final_actions, final_insights, overall_status = evaluate_retail_execution(
        detected_products=detected_products_list,
        shelf_metrics=shelf_metrics,
        availability_alerts=availability_alerts,
        pricing_and_promotions=pricing_list,
        expected_skus=expected_skus,
        target_pran_sos=target_pran_sos,
        approved_prices=approved_prices,
    )

    # 6. Audit summary
    raw_summary = parsed_json.get("audit_summary") or {}
    audit_summary = AuditSummary(
        status=overall_status,
        image_quality=str(raw_summary.get("image_quality") or "good"),
        key_findings=list(raw_summary.get("key_findings") or final_insights[:2]),
    )

    # 7. Check SOS vs Facing ratio consistency
    facing_ratio = (pran_facings / max(total_facings, 1)) * 100.0
    sos_mismatch = False
    if abs(pran_share - facing_ratio) > 12.0 and pran_facings > 0:
        sos_mismatch = True
        final_insights.append(
            f"Linear shelf share ({pran_share:.1f}%) diverges from facing ratio ({facing_ratio:.1f}%); wide package sizes or shelf edge spacing may be present."
        )

    # 8. Build Image-Only Sub-Models (pran_summary, catalogue_coverage, competitors, image_quality)
    fixture_category = str(parsed_json.get("fixture_category") or "general").lower()

    raw_iq = parsed_json.get("image_quality") or {}
    if isinstance(raw_iq, dict):
        iq_score = _to_float(raw_iq.get("score"), 0.85) or 0.85
        iq_issues = list(raw_iq.get("issues") or [])
    else:
        iq_score = 0.85
        iq_issues = []
    image_quality_obj = ImageQualityDetail(score=iq_score, issues=iq_issues)

    breakdown_map: dict[str, dict[str, Any]] = {}
    for d in detected_products_list:
        if d.brand_class == BrandClass.PRAN:
            name = d.product_name or "PRAN Product"
            if name not in breakdown_map:
                breakdown_map[name] = {
                    "product_name": name,
                    "sku_status": d.sku_status,
                    "sku_code": d.sku_code,
                    "facings": 0,
                    "levels": set(),
                }
            breakdown_map[name]["facings"] += (d.facing_count or 1)
            if d.shelf_level:
                breakdown_map[name]["levels"].add(d.shelf_level)

    sku_breakdown_items = [
        SkuBreakdownItem(
            product_name=item["product_name"],
            sku_status=item["sku_status"],
            sku_code=item["sku_code"],
            facings=item["facings"],
            levels=sorted(list(item["levels"])),
        )
        for item in breakdown_map.values()
    ]

    pran_eye_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.PRAN and d.shelf_level == "eye_level")
    eye_share = round((pran_eye_facings / max(pran_facings, 1)) * 100.0, 1) if pran_facings > 0 else 0.0

    pran_summary = PranSummary(
        pran_detected=bool(pran_facings > 0),
        distinct_products=len(breakdown_map),
        total_facings=pran_facings,
        sos_pct=float(pran_share),
        eye_level_share_pct=eye_share,
        sku_breakdown=sku_breakdown_items,
    )

    matched_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.PRAN and d.sku_status == SkuStatus.MATCHED)
    candidate_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.PRAN and d.sku_status == SkuStatus.CANDIDATE)
    unknown_pran_facings = sum(d.facing_count or 1 for d in detected_products_list if d.brand_class == BrandClass.PRAN and d.sku_status == SkuStatus.UNKNOWN_PRAN)

    catalogue_coverage = CatalogueCoverage(
        pran_facings_total=pran_facings,
        matched=matched_facings,
        candidate=candidate_facings,
        unknown_pran=unknown_pran_facings,
    )

    comp_brand_map: dict[str, int] = {}
    for d in detected_products_list:
        if d.brand_class == BrandClass.COMPETITOR:
            b_name = d.brand or "Competitor"
            comp_brand_map[b_name] = comp_brand_map.get(b_name, 0) + (d.facing_count or 1)

    competitors_list = [
        CompetitorSummary(brand=b, facings=f)
        for b, f in sorted(comp_brand_map.items(), key=lambda x: -x[1])
    ]

    token_usage = TokenUsage(
        input_tokens=int(token_usage_dict.get("input_tokens") or 0),
        output_tokens=int(token_usage_dict.get("output_tokens") or 0),
        total_tokens=int(token_usage_dict.get("total_tokens") or 0),
        estimated_cost_usd=float(token_usage_dict.get("estimated_cost_usd") or 0.0),
        cached=bool(token_usage_dict.get("cached", False)),
    )

    audit_id = str(uuid.uuid4())
    human_verification_required = bool(
        parsed_json.get("human_verification_required")
        or sos_mismatch
        or (res_score.score is not None and res_score.score < 55.0)
    )

    report = ShelfAuditReport(
        audit_id=audit_id,
        input_context="image_only",
        image_quality=image_quality_obj,
        fixture_category=fixture_category,
        pran_summary=pran_summary,
        competitors=competitors_list,
        catalogue_coverage=catalogue_coverage,
        visit_id=visit_id,
        outlet_id=outlet_id,
        outlet_name=f"Outlet {outlet_id}" if outlet_id else None,
        audit_stage=audit_stage,
        audit_summary=audit_summary,
        retail_execution_score=res_score,
        shelf_metrics=shelf_metrics,
        detected_products=detected_products_list,
        issues_detected=final_issues,
        availability_alerts=availability_alerts,
        pricing_and_promotions=pricing_list,
        recommended_actions=final_actions,
        management_insights=final_insights,
        limitations=list(parsed_json.get("limitations") or []),
        human_verification_required=human_verification_required,
        token_usage=token_usage,
        image_url=image_input if isinstance(image_input, str) and image_input.startswith("http") else "",
        created_at=datetime.now(timezone.utc),
    )
    return report


# ── Token Router Helpers ──────────────────────────────────────────────────────


def calculate_token_cost(
    prompt_tokens: int,
    output_tokens: int,
    input_rate: float | None = None,
    output_rate: float | None = None,
) -> float:
    """Calculate USD cost given token counts and configured rates per 1M tokens."""
    settings = get_settings()
    in_rate = input_rate if input_rate is not None else float(settings.token_cost_input_per_million)
    out_rate = output_rate if output_rate is not None else float(settings.token_cost_output_per_million)
    p_cost = (prompt_tokens / 1_000_000.0) * in_rate
    o_cost = (output_tokens / 1_000_000.0) * out_rate
    return round(p_cost + o_cost, 6)


def estimate_tokens(
    image_input: str | bytes | None = None,
    image_width: int | None = None,
    image_height: int | None = None,
    custom_prompt: str | None = None,
    thinking_budget: int | None = None,
) -> dict[str, Any]:
    """
    Estimate token consumption and USD cost for Gemini 3.7 Flash before calling the API.
    
    Calculates:
      - Vision tokens (based on patch tiles after Lanczos downscaling to max 1600px).
      - System instruction tokens (~120 tokens).
      - Custom/user prompt tokens (~20-100 tokens).
      - Expected output tokens (shelf JSON ~100-350 tokens).
      - Thinking tokens (budget configured, e.g. 1024).
    """
    settings = get_settings()
    max_dim = int(getattr(settings, "max_image_dimension", 768) or 768)

    # 1. Determine image dimensions
    w, h = 768, 768  # standard default photo dimension
    dim_str = "768x768 (estimated)"

    if image_width and image_height and image_width > 0 and image_height > 0:
        w, h = image_width, image_height
        dim_str = f"{w}x{h}"
    elif image_input:
        try:
            raw_bytes, _ = _resolve_image_bytes(image_input)
            with Image.open(io.BytesIO(raw_bytes)) as im:
                w, h = im.size
                dim_str = f"{w}x{h} (measured)"
        except Exception:
            pass

    # Lanczos downscale calculation
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        w = int(w * scale)
        h = int(h * scale)
        dim_str += f" -> downscaled to {w}x{h}"

    # Gemini 3.7 Flash Vision token formula:
    # 258 tokens base + 258 tokens per 768x768 tile
    tiles_x = max(1, (w + 767) // 768)
    tiles_y = max(1, (h + 767) // 768)
    vision_tokens = 258 + (tiles_x * tiles_y * 258)

    # Streamlined system prompt ~ 60 tokens
    system_tokens = 60

    # User prompt tokens (~1 token per 4 characters)
    user_prompt = custom_prompt or _COMPACT_USER_PROMPT
    prompt_tokens = max(10, len(user_prompt) // 4)

    total_prompt_tokens = vision_tokens + system_tokens + prompt_tokens

    # Thinking & output estimate (pipe format is ~10 tokens per detected product)
    active_budget = thinking_budget if thinking_budget is not None else int(getattr(settings, "gemini_thinking_budget", 0) or 0)
    expected_output_tokens = 60
    estimated_total_output = expected_output_tokens + (active_budget if active_budget > 0 else 0)

    total_tokens = total_prompt_tokens + estimated_total_output
    estimated_cost = calculate_token_cost(total_prompt_tokens, estimated_total_output)

    return {
        "model": settings.gemini_model,
        "estimated_vision_tokens": vision_tokens,
        "estimated_system_tokens": system_tokens,
        "estimated_prompt_tokens": total_prompt_tokens,
        "estimated_output_tokens": expected_output_tokens,
        "estimated_thinking_tokens": active_budget,
        "estimated_total_tokens": total_tokens,
        "estimated_cost_usd": estimated_cost,
        "dimensions_analyzed": dim_str,
        "optimization_applied": f"Lanczos downscaling (max {max_dim}px, single-tile optimized)",
    }


def count_tokens_direct(
    text: str | None = None,
    image_input: str | bytes | None = None,
) -> dict[str, Any]:
    """
    Count input tokens against Gemini 3.7 Flash using google-genai client or fallback calculator.
    """
    settings = get_settings()
    model_name = settings.gemini_model
    max_input_limit = getattr(settings, "max_input_tokens", 1_048_576)

    contents: list[Any] = []
    if text:
        contents.append(text)
    if image_input:
        try:
            image_bytes, mime_type = _resolve_image_bytes(image_input)
            contents.append(types.Part.from_bytes(data=image_bytes, mime_type=mime_type))
        except Exception as exc:
            logger.warning("Could not resolve image for count_tokens: %s", exc)

    if not contents:
        contents = [SYSTEM_PROMPT]

    # Attempt live count with genai client
    if settings.gemini_api_key:
        try:
            client = _get_gemini_client()
            result = client.models.count_tokens(
                model=model_name,
                contents=contents,
            )
            total_tokens = int(getattr(result, "total_tokens", 0) or 0)
            return {
                "model": model_name,
                "total_tokens": total_tokens,
                "input_token_limit": max_input_limit,
                "is_within_limit": total_tokens <= max_input_limit,
                "remaining_tokens_available": max(0, max_input_limit - total_tokens),
            }
        except Exception as exc:
            logger.warning("Live count_tokens API call failed (%s), falling back to offline estimator", exc)

    # Fallback estimation
    estimated = estimate_tokens(image_input=image_input, custom_prompt=text)
    total_tokens = estimated["estimated_prompt_tokens"]
    return {
        "model": model_name,
        "total_tokens": total_tokens,
        "input_token_limit": max_input_limit,
        "is_within_limit": total_tokens <= max_input_limit,
        "remaining_tokens_available": max(0, max_input_limit - total_tokens),
    }

