"""
Async HTTP client for the official Tripo Developer API v3.
Handles authentication, file upload, generation submission, task polling, and GLB download.
"""

from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from config.settings import Settings


class TripoError(RuntimeError):
    """Base error for Tripo API integration failures."""


class TripoConfigError(TripoError):
    """Raised when TRIPO_API_KEY is missing or invalidly configured."""


class TripoAuthError(TripoError):
    """Raised on 401/403 authentication failures."""


class TripoBalanceError(TripoError):
    """Raised when the Tripo account has insufficient credits/balance."""


class TripoRateLimitError(TripoError):
    """Raised when Tripo API rate limits requests (429)."""


class TripoTransientError(TripoError):
    """Raised on temporary network or 5xx upstream errors."""


class TripoTimeoutError(TripoError):
    """Raised when a Tripo API request or download times out."""


class TripoAPIError(TripoError):
    """Raised on unexpected API responses or non-zero error codes."""


@dataclass
class TripoTaskInfo:
    task_id: str
    status: str  # queued | running | success | failed | cancelled
    progress: Optional[int] = None
    model_url: Optional[str] = None
    error_message: Optional[str] = None


_INSUFFICIENT_BALANCE_CODES = {2010}


class TripoClient:
    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._settings = settings
        self._base_url = settings.tripo_base_url.rstrip("/")
        self._external_client = http_client

    def _require_api_key(self) -> str:
        key = self._settings.get_tripo_api_key()
        if not key:
            raise TripoConfigError("Tripo API key is not configured on the server.")
        return key

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._require_api_key()}"}

    def _build_client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, follow_redirects=True)

    @staticmethod
    def _classify_http_error(status_code: int, payload: Any) -> TripoError:
        message = ""
        code = None
        if isinstance(payload, dict):
            code = payload.get("code")
            message = str(payload.get("message") or payload.get("detail") or "")

        lower_msg = message.lower()
        if status_code == 402 or code in _INSUFFICIENT_BALANCE_CODES or (
            "balance" in lower_msg or "credit" in lower_msg or "insufficient" in lower_msg
        ):
            return TripoBalanceError("Insufficient Tripo API balance.")
        if status_code == 401:
            return TripoAuthError("Tripo API authentication failed.")
        if status_code == 403:
            detail = f": {message}" if message else ""
            return TripoAuthError(f"Tripo API access forbidden (403){detail}")
        if status_code == 429:
            return TripoRateLimitError("Tripo API rate limit exceeded. Please try again shortly.")
        if 500 <= status_code < 600:
            return TripoTransientError(f"Tripo API temporary server error ({status_code}).")
        detail = f": {message}" if message else ""
        return TripoAPIError(f"Tripo API request failed ({status_code}){detail}")

    @staticmethod
    def _parse_json_envelope(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            if response.status_code >= 500:
                raise TripoTransientError(
                    f"Tripo API returned non-JSON error ({response.status_code})."
                ) from exc
            raise TripoAPIError(
                f"Tripo API returned invalid JSON ({response.status_code})."
            ) from exc

        if not isinstance(payload, dict):
            raise TripoAPIError("Tripo API returned unexpected payload structure.")

        if response.status_code >= 400:
            raise TripoClient._classify_http_error(response.status_code, payload)

        code = payload.get("code")
        if code is not None and code != 0:
            raise TripoClient._classify_http_error(400, payload)

        return payload

    async def _request(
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

        req_timeout = timeout or self._settings.tripo_request_timeout_seconds

        try:
            if self._external_client is not None:
                return await self._external_client.request(
                    method, url, headers=headers, timeout=req_timeout, **kwargs
                )
            async with self._build_client(req_timeout) as client:
                return await client.request(method, url, headers=headers, **kwargs)
        except httpx.TimeoutException as exc:
            raise TripoTimeoutError("Tripo API request timed out.") from exc
        except httpx.HTTPError as exc:
            raise TripoTransientError("Network error communicating with Tripo API.") from exc

    async def upload_image(
        self,
        image_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> str:
        """POST /files -> returns data.file_token."""
        response = await self._request(
            "POST",
            "/files",
            files={"file": (filename, image_bytes, content_type)},
        )
        payload = self._parse_json_envelope(response)
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("file_token"), str) or not data["file_token"]:
            raise TripoAPIError("Tripo upload response missing file_token.")
        return data["file_token"]

    async def create_image_to_model_task(self, file_token: str) -> str:
        """POST /generation/image-to-model -> returns data.task_id."""
        body = {
            "model": self._settings.tripo_model_version,
            "input": file_token,
        }
        response = await self._request(
            "POST",
            "/generation/image-to-model",
            json=body,
        )
        payload = self._parse_json_envelope(response)
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("task_id"), str) or not data["task_id"]:
            raise TripoAPIError("Tripo generation response missing task_id.")
        return data["task_id"]

    async def get_task_status(self, tripo_task_id: str) -> TripoTaskInfo:
        """GET /tasks/{task_id} -> returns normalized TripoTaskInfo."""
        response = await self._request("GET", f"/tasks/{tripo_task_id}")
        payload = self._parse_json_envelope(response)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise TripoAPIError("Tripo task status response missing data object.")

        status = data.get("status")
        if not isinstance(status, str) or status not in {
            "queued",
            "running",
            "success",
            "failed",
            "cancelled",
        }:
            raise TripoAPIError(f"Unexpected Tripo task status: {status!r}")

        output = data.get("output")
        model_url: Optional[str] = None
        if isinstance(output, dict):
            raw_url = output.get("model_url") or output.get("pbr_model") or output.get("model")
            if isinstance(raw_url, str) and raw_url.strip():
                model_url = raw_url.strip()

        raw_progress = data.get("progress")
        progress = int(raw_progress) if isinstance(raw_progress, (int, float)) else None

        error_msg = data.get("error") or data.get("message")
        error_text = str(error_msg) if error_msg else None

        return TripoTaskInfo(
            task_id=str(data.get("task_id") or tripo_task_id),
            status=status,
            progress=progress,
            model_url=model_url,
            error_message=error_text,
        )

    async def download_glb(self, model_url: str) -> bytes:
        """
        Download generated GLB from Tripo's temporary model_url using a separate request.
        Validates URL scheme, HTTP status, and content-type before returning bytes.
        """
        parsed = urlparse(model_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise TripoAPIError("Invalid model download URL returned by Tripo.")

        dl_timeout = self._settings.tripo_download_timeout_seconds
        try:
            if self._external_client is not None:
                response = await self._external_client.get(model_url, timeout=dl_timeout)
            else:
                async with self._build_client(dl_timeout) as client:
                    response = await client.get(model_url)
        except httpx.TimeoutException as exc:
            raise TripoTimeoutError("Timed out downloading generated GLB model.") from exc
        except httpx.HTTPError as exc:
            raise TripoTransientError("Network error downloading generated GLB model.") from exc

        if response.status_code in (403, 404, 410):
            raise TripoAPIError(
                f"Generated model asset is unavailable or expired ({response.status_code})."
            )
        if response.status_code >= 400:
            raise TripoAPIError(f"Failed to download generated GLB ({response.status_code}).")

        content_type = (response.headers.get("content-type") or "").lower()
        if "text/html" in content_type or "application/json" in content_type:
            raise TripoAPIError("Model download returned an error page instead of a GLB file.")

        return response.content
