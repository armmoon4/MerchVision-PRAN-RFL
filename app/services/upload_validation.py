"""
app/services/upload_validation.py — shared validation for uploaded shelf photos.

Runs before any AI call so that empty, oversized or non-image uploads are rejected
with a fast 400 instead of a paid model call that fails upstream (502).
"""
from __future__ import annotations

from fastapi import HTTPException, status

from app.config import get_settings

_IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8")


def looks_like_image(data: bytes) -> bool:
    """True if the bytes start with a JPEG, PNG, GIF or WebP signature."""
    return data.startswith(_IMAGE_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def validate_image_upload(data: bytes, content_type: str | None = None) -> None:
    """
    Raise HTTP 400 unless `data` is a non-empty image within the size limit.

    The file signature decides, not the declared content type: mobile clients often
    send image/jpg or application/octet-stream for real photos, while a mislabelled
    non-image would otherwise reach the vision model.
    """
    settings = get_settings()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty.")
    if len(data) > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"File too large ({len(data) / 1024 / 1024:.1f} MB). "
                f"Maximum allowed: {settings.max_upload_size_mb} MB."
            ),
        )
    if not looks_like_image(data):
        ctype = (content_type or "unknown").lower()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported file ('{ctype}'): the upload is not a valid image. "
                f"Allowed types: {', '.join(settings.allowed_image_types)}"
            ),
        )
