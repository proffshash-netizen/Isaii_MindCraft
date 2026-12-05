"""
Mocked backend test suite for SnapTo3D MVP (Tripo Developer API v3).
No live Tripo API requests are made; zero Tripo credits are consumed.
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
from services.task_service import TaskService
from services.tripo_client import (
    TripoAuthError,
    TripoBalanceError,
    TripoClient,
    TripoConfigError,
    TripoRateLimitError,
)


def make_valid_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def make_valid_png() -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"


def make_valid_webp() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (4, 4), color=(255, 0, 0)).save(buf, format="WEBP")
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
        TRIPO_API_KEY="tsk_test_mock_key_never_used_live",
        TRIPO_BASE_URL="https://openapi.tripo3d.ai/v3",
        TRIPO_MODEL_VERSION="v3.1-20260211",
        TRIPO_POLL_INTERVAL_SECONDS=0.01,
        TRIPO_GENERATION_TIMEOUT_SECONDS=2.0,
        TRIPO_REQUEST_TIMEOUT_SECONDS=2.0,
        TRIPO_DOWNLOAD_TIMEOUT_SECONDS=2.0,
        MAX_FILE_SIZE_MB=1,
        static_dir=tmp_path / "static",
        DATABASE_PATH=tmp_path / "data" / "test.db",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_image_upload_validation_and_webp_normalization(tmp_path: Path):
    glb_svc = GlbService(tmp_path / "static", max_file_size_mb=1)

    mime, ext, name = glb_svc.validate_image_upload(make_valid_jpeg(), "../evil/photo.jpg", "image/jpeg")
    assert (mime, ext, name) == ("image/jpeg", ".jpg", "photo.jpg")

    mime, ext, _ = glb_svc.validate_image_upload(make_valid_png(), "pic.png", "image/png")
    assert (mime, ext) == ("image/png", ".png")

    webp_bytes = make_valid_webp()
    mime, ext, safe_name = glb_svc.validate_image_upload(webp_bytes, "pic.webp", "image/webp")
    assert (mime, ext) == ("image/webp", ".webp")
    norm_bytes, norm_mime, norm_name = glb_svc.normalize_for_tripo(webp_bytes, mime, safe_name)
    assert norm_mime == "image/png"
    assert norm_name == "pic.png"
    assert norm_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    with pytest.raises(ValidationError, match="empty"):
        glb_svc.validate_image_upload(b"", "empty.jpg", "image/jpeg")

    with pytest.raises(ValidationError, match="Invalid or unsupported"):
        glb_svc.validate_image_upload(b"<html>not an image</html>", "fake.jpg", "image/jpeg")

    oversized = make_valid_jpeg() + (b"\x00" * (1024 * 1024 + 100))
    with pytest.raises(ValidationError, match="File too large"):
        glb_svc.validate_image_upload(oversized, "big.jpg", "image/jpeg")


def test_missing_api_key_returns_503_and_client_raises(tmp_path: Path):
    settings = make_test_settings(tmp_path, TRIPO_API_KEY="")
    client = TripoClient(settings)

    with pytest.raises(TripoConfigError):
        asyncio.run(client.upload_image(make_valid_jpeg(), "a.jpg", "image/jpeg"))

    app = create_app(settings=settings, tripo_client=client)
    with TestClient(app) as tc:
        res = tc.post(
            "/api/upload",
            files={"file": ("product.jpg", make_valid_jpeg(), "image/jpeg")},
        )
        assert res.status_code == 503
        assert "not configured" in res.json()["detail"].lower()


def test_tripo_client_full_mocked_flow(tmp_path: Path):
    glb_bytes = make_valid_glb()
    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        if request.url.host == "openapi.tripo3d.ai":
            assert request.headers.get("Authorization") == "Bearer tsk_test_mock_key_never_used_live"
        else:
            assert "Authorization" not in request.headers

        if request.method == "POST" and request.url.path == "/v3/files":
            return httpx.Response(200, json={"code": 0, "data": {"file_token": "file_tok_123"}})

        if request.method == "POST" and request.url.path == "/v3/generation/image-to-model":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"model": "v3.1-20260211", "input": "file_tok_123"}
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "tripo_task_999"}})

        if request.method == "GET" and request.url.path == "/v3/tasks/tripo_task_999":
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"task_id": "tripo_task_999", "status": "running", "progress": 50}},
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "task_id": "tripo_task_999",
                        "status": "success",
                        "progress": 100,
                        "output": {"model_url": "https://cdn.tripo3d.ai/temp/model.glb"},
                    },
                },
            )

        if request.method == "GET" and str(request.url) == "https://cdn.tripo3d.ai/temp/model.glb":
            return httpx.Response(200, content=glb_bytes, headers={"content-type": "model/gltf-binary"})

        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            settings = make_test_settings(tmp_path)
            client = TripoClient(settings, http_client=mock_http)

            token = await client.upload_image(make_valid_jpeg(), "item.jpg", "image/jpeg")
            assert token == "file_tok_123"

            tripo_id = await client.create_image_to_model_task(token)
            assert tripo_id == "tripo_task_999"

            info1 = await client.get_task_status(tripo_id)
            assert info1.status == "running"
            assert info1.progress == 50

            info2 = await client.get_task_status(tripo_id)
            assert info2.status == "success"
            assert info2.model_url == "https://cdn.tripo3d.ai/temp/model.glb"

            downloaded = await client.download_glb(info2.model_url)
            assert downloaded == glb_bytes

    asyncio.run(run())


def test_invalid_glb_rejected():
    with pytest.raises(ValidationError, match="empty"):
        validate_glb_bytes(b"")

    with pytest.raises(ValidationError, match="HTML"):
        validate_glb_bytes(b"<html><body>404 Not Found</body></html>")

    with pytest.raises(ValidationError, match="HTML"):
        validate_glb_bytes(b'{"error": "expired"}')

    with pytest.raises(ValidationError, match="signature"):
        validate_glb_bytes(b"NOTGLTF" + b"\x00" * 32)

    bad_len = struct.pack("<4sII", b"glTF", 2, 9999) + struct.pack("<II", 4, 0x4E4F534A) + b"{}  "
    with pytest.raises(ValidationError, match="Corrupt GLB"):
        validate_glb_bytes(bad_len)


def test_tripo_api_error_and_insufficient_balance(tmp_path: Path):
    secret = "tsk_super_secret_should_never_leak"

    def make_client(status_code: int, payload: dict) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(status_code, json=payload))
        )

    async def run():
        settings = make_test_settings(tmp_path, TRIPO_API_KEY=secret)

        async with make_client(401, {"code": 401, "message": "Invalid token"}) as http:
            client = TripoClient(settings, http_client=http)
            with pytest.raises(TripoAuthError, match="authentication failed") as exc_info:
                await client.upload_image(make_valid_jpeg(), "a.jpg", "image/jpeg")
            assert secret not in str(exc_info.value)

        async with make_client(403, {"code": 2010, "message": "Insufficient credit balance"}) as http:
            client = TripoClient(settings, http_client=http)
            with pytest.raises(TripoBalanceError, match="Insufficient Tripo API balance"):
                await client.create_image_to_model_task("file_123")

        async with make_client(403, {"code": 403, "message": "Model access restricted"}) as http:
            client = TripoClient(settings, http_client=http)
            with pytest.raises(TripoAuthError, match="Model access restricted") as exc_info:
                await client.create_image_to_model_task("file_123")
            assert secret not in str(exc_info.value)

        async with make_client(402, {"code": 2010, "message": "Insufficient credit balance"}) as http:
            client = TripoClient(settings, http_client=http)
            with pytest.raises(TripoBalanceError, match="Insufficient Tripo API balance"):
                await client.create_image_to_model_task("file_123")

        async with make_client(429, {"code": 429, "message": "Too many requests"}) as http:
            client = TripoClient(settings, http_client=http)
            with pytest.raises(TripoRateLimitError):
                await client.get_task_status("task_1")

    asyncio.run(run())


def test_end_to_end_routes_and_remote_failure(tmp_path: Path):
    glb_bytes = make_valid_glb()

    def success_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/files":
            return httpx.Response(200, json={"code": 0, "data": {"file_token": "tok_ok"}})
        if request.url.path == "/v3/generation/image-to-model":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "tr_ok"}})
        if request.url.path == "/v3/tasks/tr_ok":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "task_id": "tr_ok",
                        "status": "success",
                        "progress": 100,
                        "output": {"model_url": "https://cdn.tripo3d.ai/ok.glb"},
                    },
                },
            )
        if str(request.url) == "https://cdn.tripo3d.ai/ok.glb":
            return httpx.Response(200, content=glb_bytes)
        return httpx.Response(404)

    settings = make_test_settings(tmp_path)
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(success_handler))
    app = create_app(settings=settings, tripo_client=TripoClient(settings, http_client=mock_http))

    with TestClient(app) as tc:
        root = tc.get("/")
        assert root.status_code == 200
        assert root.headers.get("x-content-type-options") == "nosniff"
        assert root.headers.get("x-frame-options") == "DENY"
        assert tc.get("/health").status_code == 200

        model_res = tc.get("/api/model")
        assert model_res.status_code == 200
        assert model_res.json()["glb_url"] == "/static/sample.glb"
        assert tc.get("/api/task/nonexistent").status_code == 404

        up = tc.post(
            "/api/upload",
            files={"file": ("cup.jpg", make_valid_jpeg(), "image/jpeg")},
        )
        assert up.status_code == 202
        task_id = up.json()["task_id"]

        final_data = None
        for _ in range(50):
            poll = tc.get(f"/api/task/{task_id}")
            assert poll.status_code == 200
            body = poll.json()
            if body["status"] in ("done", "failed"):
                final_data = body
                break
            time.sleep(0.02)

        assert final_data is not None
        assert final_data["status"] == "done"
        assert final_data["glb_url"] == f"/static/generated/{task_id}.glb"
        assert tc.get(final_data["glb_url"]).content == glb_bytes


def test_task_polling_timeout(tmp_path: Path):
    def always_running(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/files":
            return httpx.Response(200, json={"code": 0, "data": {"file_token": "tok_t"}})
        if request.url.path == "/v3/generation/image-to-model":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "tr_timeout"}})
        if request.url.path == "/v3/tasks/tr_timeout":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"task_id": "tr_timeout", "status": "running", "progress": 10}},
            )
        return httpx.Response(404)

    settings = make_test_settings(
        tmp_path,
        TRIPO_GENERATION_TIMEOUT_SECONDS=0.05,
        TRIPO_POLL_INTERVAL_SECONDS=0.01,
    )
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(always_running))
    app = create_app(settings=settings, tripo_client=TripoClient(settings, http_client=mock_http))

    with TestClient(app) as tc:
        up = tc.post("/api/upload", files={"file": ("a.jpg", make_valid_jpeg(), "image/jpeg")})
        tid = up.json()["task_id"]

        final = None
        for _ in range(50):
            body = tc.get(f"/api/task/{tid}").json()
            if body["status"] == "failed":
                final = body
                break
            time.sleep(0.02)

        assert final is not None
        assert "timed out" in final["error"].lower()


def test_persistence_across_backend_restart(tmp_path: Path):
    db_path = tmp_path / "data" / "persist.db"
    static_dir = tmp_path / "static"
    glb_bytes = make_valid_glb()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/files":
            return httpx.Response(200, json={"code": 0, "data": {"file_token": "tok_p"}})
        if request.url.path == "/v3/generation/image-to-model":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "tr_p"}})
        if request.url.path == "/v3/tasks/tr_p":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "task_id": "tr_p",
                        "status": "success",
                        "output": {"model_url": "https://cdn.tripo3d.ai/p.glb"},
                    },
                },
            )
        if str(request.url) == "https://cdn.tripo3d.ai/p.glb":
            return httpx.Response(200, content=glb_bytes)
        return httpx.Response(404)

    settings1 = make_test_settings(tmp_path, DATABASE_PATH=db_path, static_dir=static_dir)
    http1 = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app1 = create_app(settings=settings1, tripo_client=TripoClient(settings1, http_client=http1))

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
    app2 = create_app(settings=settings2, tripo_client=TripoClient(settings2))
    with TestClient(app2) as tc2:
        res = tc2.get(f"/api/task/{tid}")
        assert res.status_code == 200
        assert res.json()["status"] == "done"

        res_lost = tc2.get(f"/api/task/{interrupted_id}")
        assert res_lost.status_code == 200
        assert res_lost.json()["status"] == "failed"


def test_concurrent_task_isolation(tmp_path: Path):
    glb_a = make_valid_glb()
    glb_b = make_valid_glb()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/files":
            token = "tok_a" if b"JFIF" in request.content else "tok_b"
            return httpx.Response(200, json={"code": 0, "data": {"file_token": token}})
        if request.url.path == "/v3/generation/image-to-model":
            body = json.loads(request.content.decode("utf-8"))
            tid = "tr_a" if body["input"] == "tok_a" else "tr_b"
            return httpx.Response(200, json={"code": 0, "data": {"task_id": tid}})
        if request.url.path == "/v3/tasks/tr_a":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"task_id": "tr_a", "status": "success", "output": {"model_url": "https://cdn.tripo3d.ai/a.glb"}}},
            )
        if request.url.path == "/v3/tasks/tr_b":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"task_id": "tr_b", "status": "success", "output": {"model_url": "https://cdn.tripo3d.ai/b.glb"}}},
            )
        if str(request.url) == "https://cdn.tripo3d.ai/a.glb":
            return httpx.Response(200, content=glb_a)
        if str(request.url) == "https://cdn.tripo3d.ai/b.glb":
            return httpx.Response(200, content=glb_b)
        return httpx.Response(404)

    settings = make_test_settings(tmp_path)
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings, tripo_client=TripoClient(settings, http_client=mock_http))

    with TestClient(app) as tc:
        r1 = tc.post("/api/upload", files={"file": ("a.jpg", make_valid_jpeg(), "image/jpeg")})
        r2 = tc.post("/api/upload", files={"file": ("b.png", make_valid_png(), "image/png")})
        tid1, tid2 = r1.json()["task_id"], r2.json()["task_id"]
        assert tid1 != tid2

        s1 = s2 = None
        for _ in range(50):
            s1 = tc.get(f"/api/task/{tid1}").json()
            s2 = tc.get(f"/api/task/{tid2}").json()
            if s1["status"] == "done" and s2["status"] == "done":
                break
            time.sleep(0.02)

        assert s1["status"] == "done" and s2["status"] == "done"
        assert s1["glb_url"] != s2["glb_url"]
