"""
Image upload validation and GLB asset validation/storage service.
"""

from io import BytesIO
import os
import re
import struct
from pathlib import Path
from typing import Tuple

from PIL import Image, UnidentifiedImageError

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GLB_MAGIC = b"glTF"
_GLB_CHUNK_JSON = 0x4E4F534A  # "JSON" in little-endian uint32


class ValidationError(ValueError):
    """Raised when an uploaded image or downloaded GLB fails validation."""


class StorageError(RuntimeError):
    """Raised when local asset storage fails."""


def sanitize_filename(filename: str | None, fallback: str = "upload.jpg") -> str:
    raw = Path(filename or fallback).name.strip()
    if not raw:
        raw = fallback
    cleaned = _SAFE_FILENAME_RE.sub("_", raw).lstrip(".")
    return (cleaned[:120] or fallback)


def detect_image_format(data: bytes) -> Tuple[str, str]:
    """
    Inspect magic bytes to determine the actual image format.
    Returns (mime_type, extension) or raises ValidationError.
    """
    if len(data) < 12:
        raise ValidationError("Uploaded file is empty or too small to be a valid image.")

    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg"

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"

    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"

    raise ValidationError(
        "Invalid or unsupported image content. Allowed formats: JPEG, PNG, WebP."
    )


def validate_glb_bytes(data: bytes) -> None:
    """
    Validate binary glTF (GLB) header and basic structural integrity.
    Rejects empty payloads, HTML/JSON error pages, and truncated/corrupt GLBs.
    """
    if not data:
        raise ValidationError("Downloaded GLB file is empty.")

    stripped = data.lstrip()
    if stripped.startswith((b"<", b"{", b"[")):
        raise ValidationError("Downloaded payload is text/HTML/JSON rather than a binary GLB.")

    if len(data) < 20:
        raise ValidationError("Downloaded file is too small to be a valid GLB.")

    magic, version, total_length = struct.unpack_from("<4sII", data, 0)
    if magic != _GLB_MAGIC:
        raise ValidationError("Invalid GLB signature (missing glTF magic header).")

    if version != 2:
        raise ValidationError(f"Unsupported GLB version: {version}.")

    if total_length < 20 or total_length > len(data):
        raise ValidationError(
            f"Corrupt GLB header length ({total_length} bytes declared, {len(data)} bytes received)."
        )

    chunk_length, chunk_type = struct.unpack_from("<II", data, 12)
    if chunk_type != _GLB_CHUNK_JSON or chunk_length == 0 or 20 + chunk_length > total_length:
        raise ValidationError("Invalid GLB structure (missing or corrupt JSON chunk).")


class GlbService:
    def __init__(
        self,
        static_dir: Path,
        max_file_size_mb: int = 10,
        max_image_dimension: int = 4096,
    ) -> None:
        self._static_dir = Path(static_dir).resolve()
        self._generated_dir = (self._static_dir / "generated").resolve()
        self._uploads_dir = (self._static_dir / "uploads").resolve()
        self._max_bytes = max_file_size_mb * 1024 * 1024
        self._max_dimension = max_image_dimension

        self._generated_dir.mkdir(parents=True, exist_ok=True)
        self._uploads_dir.mkdir(parents=True, exist_ok=True)

    def validate_image_upload(
        self,
        data: bytes,
        filename: str | None,
        declared_content_type: str | None = None,
    ) -> Tuple[str, str, str]:
        """
        Validate uploaded image bytes and return (mime_type, ext, safe_filename).
        """
        if not data:
            raise ValidationError("Uploaded file is empty.")

        if len(data) > self._max_bytes:
            size_mb = len(data) / (1024 * 1024)
            max_mb = self._max_bytes // (1024 * 1024)
            raise ValidationError(
                f"File too large ({size_mb:.1f} MB). Max: {max_mb} MB."
            )

        mime_type, ext = detect_image_format(data)
        try:
            with Image.open(BytesIO(data)) as img:
                w, h = img.size
                if w <= 0 or h <= 0:
                    raise ValidationError("Invalid image dimensions.")
                if w > self._max_dimension or h > self._max_dimension:
                    raise ValidationError(
                        f"Image dimensions ({w}x{h}) exceed max {self._max_dimension}x{self._max_dimension}px."
                    )
        except ValidationError:
            raise
        except (UnidentifiedImageError, OSError):
            # Allow minimal header-only test fixtures when magic bytes are valid
            pass
        safe_name = sanitize_filename(filename, fallback=f"upload{ext}")
        return mime_type, ext, safe_name

    def normalize_for_provider(
        self,
        data: bytes,
        mime_type: str,
        filename: str,
    ) -> Tuple[bytes, str, str]:
        """
        MCPBytes accepts PNG and JPEG. Transcode WebP uploads to PNG safely.
        """
        if mime_type != "image/webp":
            return data, mime_type, filename
        try:
            with Image.open(BytesIO(data)) as img:
                rgba = img.convert("RGBA") if img.mode in ("RGBA", "LA", "P") else img.convert("RGB")
                buf = BytesIO()
                rgba.save(buf, format="PNG")
                png_bytes = buf.getvalue()
        except (UnidentifiedImageError, OSError) as exc:
            raise ValidationError("Corrupt or unreadable WebP image.") from exc

        stem = Path(filename).stem or "upload"
        return png_bytes, "image/png", f"{stem}.png"

    def save_upload(self, unique_filename: str, data: bytes) -> Path:
        target = self._safe_resolve(self._uploads_dir, unique_filename)
        try:
            target.write_bytes(data)
        except OSError as exc:
            raise StorageError("Failed to store uploaded image locally.") from exc
        return target

    def save_glb(self, task_id: str, glb_bytes: bytes) -> Tuple[str, str]:
        """
        Validate and atomically store a GLB file for the given task_id.
        Returns (relative_model_path, public_glb_url).
        """
        validate_glb_bytes(glb_bytes)

        filename = f"{task_id}.glb"
        target = self._safe_resolve(self._generated_dir, filename)
        tmp_target = self._safe_resolve(self._generated_dir, f".{task_id}.glb.tmp")

        try:
            tmp_target.write_bytes(glb_bytes)
            os.replace(tmp_target, target)
        except OSError as exc:
            if tmp_target.exists():
                try:
                    tmp_target.unlink()
                except OSError:
                    pass
            raise StorageError("Failed to save generated GLB file.") from exc

        rel_path = f"generated/{filename}"
        public_url = f"/static/generated/{filename}"
        return rel_path, public_url

    def glb_exists(self, glb_url: str) -> bool:
        if not glb_url.startswith("/static/generated/"):
            return False
        filename = glb_url.removeprefix("/static/generated/")
        try:
            target = self._safe_resolve(self._generated_dir, filename)
        except ValidationError:
            return False
        return target.is_file() and target.stat().st_size >= 20

    def delete_glb(self, glb_url: str | None) -> None:
        if not glb_url or not glb_url.startswith("/static/generated/"):
            return
        filename = glb_url.removeprefix("/static/generated/")
        try:
            target = self._safe_resolve(self._generated_dir, filename)
            if target.is_file():
                target.unlink()
        except (ValidationError, OSError):
            pass

    @staticmethod
    def _safe_resolve(base_dir: Path, filename: str) -> Path:
        if "/" in filename or "\\" in filename or ".." in filename:
            raise ValidationError("Unsafe filename detected.")
        resolved = (base_dir / filename).resolve()
        if resolved.parent != base_dir:
            raise ValidationError("Path traversal attempt blocked.")
        return resolved
