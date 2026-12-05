"""
app/config.py — Application configuration loaded from .env via pydantic-settings.
"""
from __future__ import annotations

from functools import lru_cache
from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Database ──────────────────────────────────────────────────────────────
    database_url: str = "sqlite:///./pran_rfl.db"

    # ── AI Provider ───────────────────────────────────────────────────────────
    # Options: "openrouter" (default) or "gemini"
    ai_provider: str = "openrouter"

    # ── OpenRouter ────────────────────────────────────────────────────────────
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "google/gemini-3.7-flash"
    openrouter_timeout_seconds: int = 60
    openrouter_max_tokens: int = 3000
    # OpenRouter reasoning control ("none", "low", "medium", "high") for Gemini 3.7 Flash
    openrouter_reasoning_effort: str = "low"
    openrouter_reasoning_max_tokens: int = 1024
    # OpenRouter provider routing for the same model: "latency" (default) picks the
    # fastest healthy host; "throughput" / "price" / "" (OpenRouter default balancing).
    openrouter_provider_sort: str = "latency"

    # Retries for transient AI errors only (429 / 5xx / timeouts / connection drops).
    ai_max_retries: int = 2
    # Hedged requests (tail-latency cut): if the model has produced no output after this
    # many seconds, fire one backup request and keep whichever answers first; the loser
    # is cancelled. Typical time-to-first-token is ~3 s, so this only fires on stalls.
    # 0 disables hedging.
    ai_hedge_after_seconds: float = 6.0
    # Model for the hedged backup. A different model runs on separate provider capacity,
    # so a backup still helps when the primary model's queue is congested (the usual cause
    # of slow first tokens). gemini-3.8-flash matched 3.7 on the accuracy benchmark.
    # Empty = reuse the primary model.
    ai_hedge_model: str = "google/gemini-3.8-flash"

    # ── Google Gemini Direct ──────────────────────────────────────────────────
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.7-flash"
    gemini_timeout_seconds: int = 60
    gemini_thinking_budget: int = 1024  # Deep reasoning for high accuracy shelf audit
    gemini_thinking_level: str = "low"  # low, medium, or high
    max_image_dimension: int = 1024  # Optimized vision dimension preserving package text and labels at low latency

    # ── Token Limits (Gemini 3.7 Flash) ───────────────────────────────────────
    max_input_tokens: int = 1_048_576
    max_output_tokens: int = 3000

    # ── Token Pricing (USD per 1M tokens) ─────────────────────────────────────
    # OpenRouter listed rates for google/gemini-3.7-flash: $0.75/1M input, $3.75/1M output
    token_cost_input_per_million: float = 0.75
    token_cost_output_per_million: float = 3.75

    # ── Image-Only Mode Benchmarks & Catalogue Thresholds ────────────────────
    sos_benchmark_pct: float = 30.0
    sos_benchmark_source: str = "default"
    sos_issue_threshold_pct: float = 15.0

    catalogue_similarity_threshold: float = 0.55
    catalogue_match_threshold: float = 0.78
    catalogue_margin_min: float = 0.05

    prompt_version: str = "v3_image_only"
    rules_version: str = "v3_image_only"

    # ── Local Storage ─────────────────────────────────────────────────────────
    # Base URL used to construct public image_url (e.g. http://localhost:8000)
    storage_base_url: str = ""
    # Directory where uploaded images are written (relative to cwd)
    storage_media_dir: str = "media/uploads"

    # ── Upload Constraints ────────────────────────────────────────────────────
    max_upload_size_mb: int = 10
    allowed_image_types: List[str] = ["image/jpeg", "image/png", "image/webp"]

    # ── CORS ──────────────────────────────────────────────────────────────────
    cors_allowed_origins: str = "http://localhost:3000,http://localhost:8000"

    @property
    def cors_origins_list(self) -> List[str]:
        """Split the comma-separated CORS string into a list."""
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
