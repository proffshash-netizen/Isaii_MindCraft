"""
Async HTTP client for the official MCPBytes REST API v1.
Handles pre-signed upload creation, binary PUT upload, idempotent 3D job submission,
job status polling, and secure GLB download.
"""

from dataclasses import dataclass
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

import httpx

from config.settings import Settings


class MCPBytesError(RuntimeError):
    """Base error for MCPBytes API integration failures."""


class MCPBytesConfigError(MCPBytesError):
    """Raised when MCPBYTES_API_KEY or provider configuration is missing."""


class MCPBytesAuthError(MCPBytesError):
    """Raised on 401/403 authentication or permission failures."""


class MCPBytesBalanceError(MCPBytesError):
    """Raised when the MCPBytes account has insufficient credits/balance."""


class MCPBytesConflictError(MCPBytesError):
    """Raised on 409 idempotency/conflict errors."""


class MCPBytesRateLimitError(MCPBytesError):
    """Raised when MCPBytes API rate limits requests (429)."""


class MCPBytesTransientError(MCPBytesError):
    """Raised on temporary network or 5xx upstream errors."""


class MCPBytesTimeoutError(MCPBytesError):
    """Raised when an MCPBytes API request or download times out."""


class MCPBytesAPIError(MCPBytesError):
    """Raised on unexpected API responses, 404/422 errors, or malformed payloads."""


@dataclass
class MCPBytesJobInfo:
    job_id: str
    status: str  # queued | running | succeeded | failed | expired
    progress: Optional[int] = None
    model_url: Optional[str] = None
    error_message: Optional[str] = None


def _validate_https_url(url: str, label: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise MCPBytesAPIError(f"Invalid {label}: HTTPS URL with valid host required.")
    return url


class MCPBytesClient:
    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._settings = settings
        self._base_url = _validate_https_url(
            settings.mcpbytes_base_url.rstrip("/"),
            "MCPBYTES_BASE_URL",
        )
        self._external_client = http_client

    def _require_api_key(self) -> str:
        key = self._settings.get_mcpbytes_api_key()
        if not key:
            raise MCPBytesConfigError("MCPBytes API key is not configured on the server.")
        return key

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._require_api_key()}"}

    def _build_client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, follow_redirects=True)

    @staticmethod
    def _classify_http_error(status_code: int, payload: Any) -> MCPBytesError:
        message = ""
        if isinstance(payload, dict):
            raw_err = payload.get("error")
            if isinstance(raw_err, dict):
                message = str(raw_err.get("message") or raw_err.get("detail") or "")
            if not message:
                message = str(payload.get("message") or payload.get("detail") or "")

        lower_msg = message.lower()
        if status_code == 402 or (
            "balance" in lower_msg or "credit" in lower_msg or "insufficient" in lower_msg
        ):
            return MCPBytesBalanceError("Insufficient MCPBytes API credits.")
        if status_code == 401:
            return MCPBytesAuthError("MCPBytes API authentication failed.")
        if status_code == 403:
            detail = f": {message}" if message else ""
            return MCPBytesAuthError(f"MCPBytes API access forbidden (403){detail}")
        if status_code == 404:
            return MCPBytesAPIError("MCPBytes resource not found (404).")
        if status_code == 409:
            detail = f": {message}" if message else ""
            return MCPBytesConflictError(f"MCPBytes request conflict (409){detail}")
        if status_code == 422:
            detail = f": {message}" if message else ""
            return MCPBytesAPIError(f"MCPBytes validation error (422){detail}")
        if status_code == 429:
            return MCPBytesRateLimitError("MCPBytes API rate limit exceeded. Please try again shortly.")
        if 500 <= status_code < 600:
            return MCPBytesTransientError(f"MCPBytes API temporary server error ({status_code}).")
        detail = f": {message}" if message else ""
        return MCPBytesAPIError(f"MCPBytes API request failed ({status_code}){detail}")

    @staticmethod
    def _parse_json(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            if response.status_code >= 500:
                raise MCPBytesTransientError(
                    f"MCPBytes API returned non-JSON error ({response.status_code})."
                ) from exc
            raise MCPBytesAPIError(
                f"MCPBytes API returned invalid JSON ({response.status_code})."
            ) from exc

        if not isinstance(payload, dict):
            raise MCPBytesAPIError("MCPBytes API returned unexpected payload structure.")

        if response.status_code >= 400:
            raise MCPBytesClient._classify_http_error(response.status_code, payload)

        return payload

    async def _api_request(
        self,
        method: str,
        path: str,
        *,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        headers = self._auth_headers()
        if "headers" in kwargs and kwargs["headers"]:
            headers.update(kwargs.pop("headers"))

        req_timeout = timeout or self._settings.mcpbytes_request_timeout_seconds
        try:
            if self._external_client is not None:
                return await self._external_client.request(
                    method, url, headers=headers, timeout=req_timeout, **kwargs
                )
            async with self._build_client(req_timeout) as client:
                return await client.request(method, url, headers=headers, **kwargs)
        except httpx.TimeoutException as exc:
            raise MCPBytesTimeoutError("MCPBytes API request timed out.") from exc
        except httpx.HTTPError as exc:
            raise MCPBytesTransientError("Network error communicating with MCPBytes API.") from exc

    async def create_upload(self, filename: str) -> Tuple[str, str]:
        """POST /uploads -> returns (upload_id, upload_url)."""
        response = await self._api_request(
            "POST",
            "/uploads",
            json={"filename": filename},
        )
        payload = self._parse_json(response)
        upload_id = payload.get("upload_id")
        upload_url = payload.get("url") or payload.get("upload_url")
        if not isinstance(upload_id, str) or not upload_id.strip():
            raise MCPBytesAPIError("MCPBytes upload response missing upload_id.")
        if not isinstance(upload_url, str) or not upload_url.strip():
            raise MCPBytesAPIError("MCPBytes upload response missing upload URL.")
        return upload_id.strip(), _validate_https_url(upload_url.strip(), "upload URL")

    async def upload_binary(
        self,
        upload_url: str,
        image_bytes: bytes,
        content_type: str,
    ) -> None:
        """PUT <upload_url> with raw image bytes (no Authorization header)."""
        _validate_https_url(upload_url, "upload URL")
        req_timeout = self._settings.mcpbytes_request_timeout_seconds
        headers = {"Content-Type": content_type}
        try:
            if self._external_client is not None:
                response = await self._external_client.put(
                    upload_url,
                    content=image_bytes,
                    headers=headers,
                    timeout=req_timeout,
                )
            else:
                async with self._build_client(req_timeout) as client:
                    response = await client.put(
                        upload_url,
                        content=image_bytes,
                        headers=headers,
                    )
        except httpx.TimeoutException as exc:
            raise MCPBytesTimeoutError("Timed out uploading image to MCPBytes storage.") from exc
        except httpx.HTTPError as exc:
            raise MCPBytesTransientError("Network error uploading image to MCPBytes storage.") from exc

        if response.status_code >= 400:
            raise MCPBytesAPIError(
                f"MCPBytes storage upload failed ({response.status_code})."
            )

    async def create_generation_job(
        self,
        upload_id: str,
        idempotency_key: str,
    ) -> str:
        """POST /tools/create_3d_model_from_image/jobs -> returns job_id."""
        body = {
            "upload_id": upload_id,
            "options": {
                "quality": self._settings.mcpbytes_quality,
            },
            "idempotency_key": idempotency_key,
        }
        response = await self._api_request(
            "POST",
            "/tools/create_3d_model_from_image/jobs",
            json=body,
        )
        payload = self._parse_json(response)
        job_id = payload.get("job_id") or payload.get("id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise MCPBytesAPIError("MCPBytes job response missing job_id.")
        return job_id.strip()

    async def get_job_status(self, job_id: str) -> MCPBytesJobInfo:
        """GET /jobs/{job_id} -> returns normalized MCPBytesJobInfo."""
        response = await self._api_request("GET", f"/jobs/{job_id}")
        payload = self._parse_json(response)

        status = payload.get("status")
        if not isinstance(status, str) or status not in {
            "queued",
            "running",
            "succeeded",
            "failed",
            "expired",
        }:
            raise MCPBytesAPIError(f"Unexpected MCPBytes job status: {status!r}")

        model_url: Optional[str] = None
        result = payload.get("result")
        if isinstance(result, dict):
            files = result.get("files")
            if isinstance(files, list):
                for item in files:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or item.get("filename") or "").strip()
                    if name == "model.glb":
                        raw_url = item.get("url")
                        if isinstance(raw_url, str) and raw_url.strip():
                            model_url = _validate_https_url(raw_url.strip(), "model.glb URL")
                            break

        raw_progress = payload.get("progress")
        progress = int(raw_progress) if isinstance(raw_progress, (int, float)) else None

        err_obj = payload.get("error")
        error_text: Optional[str] = None
        if isinstance(err_obj, dict):
            error_text = str(err_obj.get("message") or err_obj.get("detail") or "") or None
        elif err_obj:
            error_text = str(err_obj)
        elif payload.get("message"):
            error_text = str(payload.get("message"))

        return MCPBytesJobInfo(
            job_id=str(payload.get("job_id") or payload.get("id") or job_id),
            status=status,
            progress=progress,
            model_url=model_url,
            error_message=error_text,
        )

    async def download_glb(self, model_url: str) -> bytes:
        """
        Download model.glb from MCPBytes result URL using a separate request
        without Authorization headers.
        """
        _validate_https_url(model_url, "model.glb URL")
        dl_timeout = self._settings.mcpbytes_download_timeout_seconds
        try:
            if self._external_client is not None:
                response = await self._external_client.get(model_url, timeout=dl_timeout)
            else:
                async with self._build_client(dl_timeout) as client:
                    response = await client.get(model_url)
        except httpx.TimeoutException as exc:
            raise MCPBytesTimeoutError("Timed out downloading generated GLB model.") from exc
        except httpx.HTTPError as exc:
            raise MCPBytesTransientError("Network error downloading generated GLB model.") from exc

        if response.status_code in (403, 404, 410):
            raise MCPBytesAPIError(
                f"Generated model asset is unavailable or expired ({response.status_code})."
            )
        if response.status_code >= 400:
            raise MCPBytesAPIError(f"Failed to download generated GLB ({response.status_code}).")

        content_type = (response.headers.get("content-type") or "").lower()
        if "text/html" in content_type or "application/json" in content_type:
            raise MCPBytesAPIError("Model download returned an error page instead of a GLB file.")

        return response.content
