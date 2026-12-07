"""
Mocked backend test suite for SnapTo3D (MCPBytes REST API v1).
No live MCPBytes or Tripo API requests are made; zero credits are consumed.
"""

import asyncio
from io import BytesIO
import json
from pathlib import Path
import struct
import time

import httpx
from PIL import Image
import pytest
from fastapi.testclient import TestClient

from config.settings import Settings
from main import create_app
from services.glb_service import GlbService, ValidationError, validate_glb_bytes
from services.mcpbytes_client import (
    MCPBytesAuthError,
    MCPBytesBalanceError,
    MCPBytesClient,
    MCPBytesConfigError,
    MCPBytesRateLimitError,
)
from services.task_service import TaskService


def make_valid_jpeg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color=(10, 20, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def make_valid_png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color=(30, 20, 10)).save(buf, format="PNG")
    return buf.getvalue()


def make_valid_webp() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color=(255, 0, 0)).save(buf, format="WEBP")
    return buf.getvalue()


def make_valid_glb() -> bytes:
    json_chunk = b'{"asset":{"version":"2.0"}}'
    while len(json_chunk) % 4 != 0:
        json_chunk += b" "
    total_length = 12 + 8 + len(json_chunk)
    header = struct.pack("<4sII", b"glTF", 2, total_length)
    chunk_header = struct.pack("<II", len(json_chunk), 0x4E4F534A)
    return header + chunk_header + json_chunk


def make_test_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        GENERATION_PROVIDER="mcpbytes",
        MCPBYTES_API_KEY="mcp_test_mock_key_never_used_live",
        MCPBYTES_BASE_URL="https://api.mcpbytes.com/v1",
        MCPBYTES_QUALITY="economy",
        MCPBYTES_POLL_INTERVAL_SECONDS=0.01,
        MCPBYTES_GENERATION_TIMEOUT_SECONDS=2.0,
        MCPBYTES_REQUEST_TIMEOUT_SECONDS=2.0,
        MCPBYTES_DOWNLOAD_TIMEOUT_SECONDS=2.0,
        MAX_FILE_SIZE_MB=1,
        MAX_IMAGE_DIMENSION=1024,
        MAX_CONCURRENT_JOBS=2,
        UPLOAD_RATE_LIMIT_PER_MINUTE=50,
        REQUIRE_UPLOAD_ACCESS_CODE=False,
        UPLOAD_ACCESS_CODE="test-upload-code-secret",
        static_dir=tmp_path / "static",
        DATABASE_PATH=tmp_path / "data" / "test.db",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_image_upload_validation_dimensions_and_webp(tmp_path: Path):
    glb_svc = GlbService(tmp_path / "static", max_file_size_mb=1, max_image_dimension=64)

    mime, ext, name = glb_svc.validate_image_upload(make_valid_jpeg(), "../evil/photo.jpg", "image/jpeg")
    assert (mime, ext, name) == ("image/jpeg", ".jpg", "photo.jpg")

    mime, ext, _ = glb_svc.validate_image_upload(make_valid_png(), "pic.png", "image/png")
    assert (mime, ext) == ("image/png", ".png")

    webp_bytes = make_valid_webp()
    mime, ext, safe_name = glb_svc.validate_image_upload(webp_bytes, "pic.webp", "image/webp")
    assert (mime, ext) == ("image/webp", ".webp")
    norm_bytes, norm_mime, norm_name = glb_svc.normalize_for_provider(webp_bytes, mime, safe_name)
    assert norm_mime == "image/png"
    assert norm_name == "pic.png"
    assert norm_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # Exceeds pixel dimension limit (100x100 > 64x64)
    big_dim_buf = BytesIO()
    Image.new("RGB", (100, 100), color=(0, 0, 0)).save(big_dim_buf, format="PNG")
    with pytest.raises(ValidationError, match="dimensions"):
        glb_svc.validate_image_upload(big_dim_buf.getvalue(), "huge.png", "image/png")

    with pytest.raises(ValidationError, match="empty"):
        glb_svc.validate_image_upload(b"", "empty.jpg", "image/jpeg")

    with pytest.raises(ValidationError, match="Invalid or unsupported"):
        glb_svc.validate_image_upload(b"<html>not an image</html>", "fake.jpg", "image/jpeg")


def test_missing_api_key_returns_503_and_never_leaks_secrets(tmp_path: Path):
    settings = make_test_settings(tmp_path, MCPBYTES_API_KEY="")
    client = MCPBytesClient(settings)

    with pytest.raises(MCPBytesConfigError, match="not configured"):
        asyncio.run(client.create_upload("a.jpg"))

    app = create_app(settings=settings, provider_client=client)
    with TestClient(app) as tc:
        health = tc.get("/health")
        assert health.status_code == 200
        assert health.json()["provider"] == "mcpbytes"
        assert health.json()["configured"] is False

        res = tc.post(
            "/api/upload",
            files={"file": ("product.jpg", make_valid_jpeg(), "image/jpeg")},
        )
        assert res.status_code == 503
        assert "not configured" in res.json()["detail"].lower()


def test_mcpbytes_client_full_mocked_flow(tmp_path: Path):
    glb_bytes = make_valid_glb()
    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        if request.url.host == "api.mcpbytes.com":
            assert request.headers.get("Authorization") == "Bearer mcp_test_mock_key_never_used_live"
        else:
            assert "Authorization" not in request.headers

        if request.method == "POST" and request.url.path == "/v1/uploads":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"filename": "item.jpg"}
            return httpx.Response(
                200,
                json={"upload_id": "up_123", "url": "https://storage.mcpbytes.com/put/up_123"},
            )

        if request.method == "PUT" and str(request.url) == "https://storage.mcpbytes.com/put/up_123":
            assert request.content.startswith(b"\xff\xd8\xff")
            return httpx.Response(200)

        if request.method == "POST" and request.url.path == "/v1/tools/create_3d_model_from_image/jobs":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {
                "upload_id": "up_123",
                "options": {"quality": "economy"},
                "idempotency_key": "idem_001",
            }
            return httpx.Response(200, json={"job_id": "job_999"})

        if request.method == "GET" and request.url.path == "/v1/jobs/job_999":
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(200, json={"job_id": "job_999", "status": "queued"})
            if poll_calls == 2:
                return httpx.Response(200, json={"job_id": "job_999", "status": "running", "progress": 60})
            return httpx.Response(
                200,
                json={
                    "job_id": "job_999",
                    "status": "succeeded",
                    "result": {
                        "files": [
                            {"name": "model_preview.png", "url": "https://cdn.mcpbytes.com/preview.png"},
                            {"name": "model.glb", "url": "https://cdn.mcpbytes.com/model.glb"},
                        ]
                    },
                },
            )

        if request.method == "GET" and str(request.url) == "https://cdn.mcpbytes.com/model.glb":
            return httpx.Response(200, content=glb_bytes, headers={"content-type": "model/gltf-binary"})

        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            settings = make_test_settings(tmp_path)
            client = MCPBytesClient(settings, http_client=mock_http)

            upload_id, upload_url = await client.create_upload("item.jpg")
            assert upload_id == "up_123"
            await client.upload_binary(upload_url, make_valid_jpeg(), "image/jpeg")

            job_id = await client.create_generation_job(upload_id, "idem_001")
            assert job_id == "job_999"

            assert (await client.get_job_status(job_id)).status == "queued"
            running = await client.get_job_status(job_id)
            assert running.status == "running" and running.progress == 60

            done = await client.get_job_status(job_id)
            assert done.status == "succeeded"
            assert done.model_url == "https://cdn.mcpbytes.com/model.glb"

            downloaded = await client.download_glb(done.model_url)
            assert downloaded == glb_bytes

    asyncio.run(run())


def test_invalid_glb_rejected():
    with pytest.raises(ValidationError, match="empty"):
        validate_glb_bytes(b"")

    with pytest.raises(ValidationError, match="HTML"):
        validate_glb_bytes(b"<html><body>404 Not Found</body></html>")

    with pytest.raises(ValidationError, match="signature"):
        validate_glb_bytes(b"NOTGLTF" + b"\x00" * 32)


def test_mcpbytes_error_classification_and_no_secret_leak(tmp_path: Path):
    secret = "mcp_super_secret_should_never_leak"

    def make_client(status_code: int, payload: dict) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(status_code, json=payload))
        )

    async def run():
        settings = make_test_settings(tmp_path, MCPBYTES_API_KEY=secret)

        async with make_client(401, {"error": {"message": "Invalid API key"}}) as http:
            client = MCPBytesClient(settings, http_client=http)
            with pytest.raises(MCPBytesAuthError, match="authentication failed") as exc_info:
                await client.create_upload("a.jpg")
            assert secret not in str(exc_info.value)

        async with make_client(403, {"message": "Insufficient credit balance"}) as http:
            client = MCPBytesClient(settings, http_client=http)
            with pytest.raises(MCPBytesBalanceError, match="Insufficient MCPBytes API credits"):
                await client.create_generation_job("up_1", "idem_1")

        async with make_client(403, {"message": "Model access restricted"}) as http:
            client = MCPBytesClient(settings, http_client=http)
            with pytest.raises(MCPBytesAuthError, match="Model access restricted") as exc_info:
                await client.create_generation_job("up_1", "idem_1")
            assert secret not in str(exc_info.value)

        async with make_client(429, {"message": "Rate limit exceeded"}) as http:
            client = MCPBytesClient(settings, http_client=http)
            with pytest.raises(MCPBytesRateLimitError):
                await client.get_job_status("job_1")

    asyncio.run(run())


def test_end_to_end_routes_and_cache_idempotency(tmp_path: Path):
    glb_bytes = make_valid_glb()
    job_posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal job_posts
        if request.url.path == "/v1/uploads":
            return httpx.Response(200, json={"upload_id": "up_ok", "url": "https://storage.mcpbytes.com/put/up_ok"})
        if str(request.url) == "https://storage.mcpbytes.com/put/up_ok":
            return httpx.Response(200)
        if request.url.path == "/v1/tools/create_3d_model_from_image/jobs":
            job_posts += 1
            return httpx.Response(200, json={"job_id": "job_ok"})
        if request.url.path == "/v1/jobs/job_ok":
            return httpx.Response(
                200,
                json={
                    "job_id": "job_ok",
                    "status": "succeeded",
                    "result": {"files": [{"name": "model.glb", "url": "https://cdn.mcpbytes.com/ok.glb"}]},
                },
            )
        if str(request.url) == "https://cdn.mcpbytes.com/ok.glb":
            return httpx.Response(200, content=glb_bytes)
        return httpx.Response(404)

    settings = make_test_settings(tmp_path)
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings, provider_client=MCPBytesClient(settings, http_client=mock_http))

    with TestClient(app) as tc:
        img = make_valid_jpeg()
        up = tc.post("/api/upload", files={"file": ("cup.jpg", img, "image/jpeg")})
        assert up.status_code == 202
        task_id = up.json()["task_id"]

        final_data = None
        for _ in range(50):
            body = tc.get(f"/api/task/{task_id}").json()
            if body["status"] in ("done", "failed"):
                final_data = body
                break
            time.sleep(0.02)

        assert final_data is not None
        assert final_data["status"] == "done"
        assert final_data["glb_url"] == f"/static/generated/{task_id}.glb"
        assert tc.get(final_data["glb_url"]).content == glb_bytes

        # Repeated identical upload hits cache and does NOT create a duplicate paid job
        up2 = tc.post("/api/upload", files={"file": ("cup.jpg", img, "image/jpeg")})
        assert up2.status_code == 202
        assert up2.json()["cached"] is True
        assert job_posts == 1


def test_persistence_across_backend_restart(tmp_path: Path):
    db_path = tmp_path / "data" / "persist.db"
    static_dir = tmp_path / "static"
    glb_bytes = make_valid_glb()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/uploads":
            return httpx.Response(200, json={"upload_id": "up_p", "url": "https://storage.mcpbytes.com/put/up_p"})
        if str(request.url) == "https://storage.mcpbytes.com/put/up_p":
            return httpx.Response(200)
        if request.url.path == "/v1/tools/create_3d_model_from_image/jobs":
            return httpx.Response(200, json={"job_id": "job_p"})
        if request.url.path == "/v1/jobs/job_p":
            return httpx.Response(
                200,
                json={
                    "job_id": "job_p",
                    "status": "succeeded",
                    "result": {"files": [{"name": "model.glb", "url": "https://cdn.mcpbytes.com/p.glb"}]},
                },
            )
        if str(request.url) == "https://cdn.mcpbytes.com/p.glb":
            return httpx.Response(200, content=glb_bytes)
        return httpx.Response(404)

    settings1 = make_test_settings(tmp_path, DATABASE_PATH=db_path, static_dir=static_dir)
    http1 = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app1 = create_app(settings=settings1, provider_client=MCPBytesClient(settings1, http_client=http1))

    with TestClient(app1) as tc1:
        tid = tc1.post("/api/upload", files={"file": ("p.jpg", make_valid_jpeg(), "image/jpeg")}).json()["task_id"]
        for _ in range(50):
            if tc1.get(f"/api/task/{tid}").json()["status"] == "done":
                break
            time.sleep(0.02)

    svc = TaskService(db_path)
    interrupted_id = "0" * 32
    svc.create_task(interrupted_id, "lost.jpg", "hash_lost", status="processing", progress="Running...")
    svc.close()

    settings2 = make_test_settings(tmp_path, DATABASE_PATH=db_path, static_dir=static_dir)
    app2 = create_app(settings=settings2, provider_client=MCPBytesClient(settings2))
    with TestClient(app2) as tc2:
        res = tc2.get(f"/api/task/{tid}")
        assert res.status_code == 200
        assert res.json()["status"] == "done"

        res_lost = tc2.get(f"/api/task/{interrupted_id}")
        assert res_lost.status_code == 200
        assert res_lost.json()["status"] == "failed"


def test_upload_access_code_enforcement_and_no_leak(tmp_path: Path, caplog):
    access_secret = "super-secret-upload-code-999"
    settings = make_test_settings(
        tmp_path,
        REQUIRE_UPLOAD_ACCESS_CODE=True,
        UPLOAD_ACCESS_CODE=access_secret,
        MCPBYTES_API_KEY="",
    )
    app = create_app(settings=settings, provider_client=MCPBytesClient(settings))

    with TestClient(app) as tc:
        # 1. Missing header -> 401
        r_missing = tc.post(
            "/api/upload",
            files={"file": ("a.jpg", make_valid_jpeg(), "image/jpeg")},
        )
        assert r_missing.status_code == 401
        assert access_secret not in r_missing.text

        # 2. Invalid header -> 401
        r_bad = tc.post(
            "/api/upload",
            headers={"X-Upload-Access-Code": "wrong-code"},
            files={"file": ("a.jpg", make_valid_jpeg(), "image/jpeg")},
        )
        assert r_bad.status_code == 401
        assert access_secret not in r_bad.text

        # 3. Valid header passes auth (reaches missing MCPBYTES_API_KEY 503 check)
        r_ok = tc.post(
            "/api/upload",
            headers={"X-Upload-Access-Code": access_secret},
            files={"file": ("a.jpg", make_valid_jpeg(), "image/jpeg")},
        )
        assert r_ok.status_code == 503
        assert access_secret not in r_ok.text
        assert access_secret not in caplog.text


def test_restart_recovery_resumes_polling_without_duplicate_jobs(tmp_path: Path):
    db_path = tmp_path / "data" / "recover.db"
    static_dir = tmp_path / "static"
    glb_bytes = make_valid_glb()
    job_creations = 0

    # Seed SQLite with an in-flight task that already has idempotency_key + provider_job_id
    svc = TaskService(db_path)
    recover_id = "a" * 32
    svc.create_task(
        task_id=recover_id,
        original_filename="chair.jpg",
        photo_hash="hash_chair",
        status="queued",
        progress="Job queued on MCPBytes...",
        idempotency_key="idem_persist_123",
        provider_job_id="job_resume_456",
    )
    restored = svc.get_task(recover_id)
    assert restored is not None
    assert restored.idempotency_key == "idem_persist_123"
    assert restored.provider_job_id == "job_resume_456"
    svc.close()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal job_creations
        if request.url.path == "/v1/tools/create_3d_model_from_image/jobs":
            job_creations += 1
            return httpx.Response(500, json={"message": "Should never be called on recovery"})
        if request.url.path == "/v1/jobs/job_resume_456":
            return httpx.Response(
                200,
                json={
                    "job_id": "job_resume_456",
                    "status": "succeeded",
                    "result": {"files": [{"name": "model.glb", "url": "https://cdn.mcpbytes.com/resumed.glb"}]},
                },
            )
        if str(request.url) == "https://cdn.mcpbytes.com/resumed.glb":
            return httpx.Response(200, content=glb_bytes)
        return httpx.Response(404)

    settings = make_test_settings(tmp_path, DATABASE_PATH=db_path, static_dir=static_dir)
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings, provider_client=MCPBytesClient(settings, http_client=mock_http))

    with TestClient(app) as tc:
        final = None
        for _ in range(50):
            body = tc.get(f"/api/task/{recover_id}").json()
            if body["status"] in ("done", "failed"):
                final = body
                break
            time.sleep(0.02)

        assert final is not None
        assert final["status"] == "done"
        assert final["glb_url"] == f"/static/generated/{recover_id}.glb"
        assert job_creations == 0
