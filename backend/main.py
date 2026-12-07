"""
SnapTo3D — FastAPI Backend
Accepts product image uploads, submits asynchronous 3D generation jobs to
the official MCPBytes REST API v1, polls job status, validates & stores GLBs,
and serves generated models to the Next.js + Three.js frontend.
"""

from collections import defaultdict
from contextlib import asynccontextmanager
import hashlib
import hmac
import logging
import sys
import threading
import time
from typing import Optional
import uuid

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from config.settings import Settings, get_settings
from services.generation_service import GenerationService
from services.glb_service import GlbService, StorageError, ValidationError
from services.mcpbytes_client import MCPBytesClient
from services.task_service import TaskService

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("snapto3d")

APP_VERSION = "1.1.0"


class _UploadRateLimiter:
    def __init__(self, max_requests: int, window_seconds: int = 60) -> None:
        self._max = max_requests
        self._window = window_seconds
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            recent = [t for t in self._hits[key] if t > cutoff]
            if len(recent) >= self._max:
                self._hits[key] = recent
                raise HTTPException(
                    status_code=429,
                    detail="Too many upload requests. Please wait a moment and try again.",
                )
            recent.append(now)
            self._hits[key] = recent


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def create_app(
    settings: Optional[Settings] = None,
    provider_client: Optional[MCPBytesClient] = None,
) -> FastAPI:
    cfg = settings or get_settings()
    cfg.ensure_directories()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        task_service = TaskService(cfg.database_path)
        interrupted = task_service.mark_interrupted_tasks()
        if interrupted:
            log.warning("Marked %d interrupted task(s) from previous run as failed", interrupted)

        glb_service = GlbService(
            cfg.static_dir,
            max_file_size_mb=cfg.max_file_size_mb,
            max_image_dimension=cfg.max_image_dimension,
        )
        client = provider_client or MCPBytesClient(cfg)
        generation_service = GenerationService(cfg, task_service, glb_service, client)

        application.state.settings = cfg
        application.state.task_service = task_service
        application.state.glb_service = glb_service
        application.state.provider_client = client
        application.state.generation_service = generation_service
        application.state.rate_limiter = _UploadRateLimiter(
            max_requests=cfg.upload_rate_limit_per_minute,
            window_seconds=60,
        )

        log.info(
            "SnapTo3D backend started (provider=%s, quality=%s)",
            cfg.generation_provider,
            cfg.mcpbytes_quality,
        )
        for recoverable in task_service.get_recoverable_tasks():
            generation_service.resume_task(recoverable)
        try:
            yield
        finally:
            await generation_service.shutdown()
            task_service.close()
            log.info("SnapTo3D backend shut down")

    application = FastAPI(
        title="SnapTo3D API",
        version=APP_VERSION,
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if cfg.enable_hsts:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    application.mount(
        "/static",
        StaticFiles(directory=str(cfg.static_dir)),
        name="static",
    )

    @application.get("/")
    async def root():
        return {"status": "ok", "service": "SnapTo3D API", "version": APP_VERSION}

    @application.get("/health")
    async def health(request: Request):
        app_cfg: Settings = request.app.state.settings
        return {
            "status": "ok",
            "service": "SnapTo3D API",
            "version": APP_VERSION,
            "provider": app_cfg.generation_provider,
            "configured": bool(app_cfg.get_mcpbytes_api_key()),
        }

    @application.post("/api/upload")
    async def upload_image(request: Request, file: UploadFile = File(...)):
        app_cfg: Settings = request.app.state.settings
        task_service: TaskService = request.app.state.task_service
        glb_service: GlbService = request.app.state.glb_service
        generation_service: GenerationService = request.app.state.generation_service
        rate_limiter: _UploadRateLimiter = request.app.state.rate_limiter

        rate_limiter.check(_client_ip(request))

        if app_cfg.require_upload_access_code:
            expected_code = app_cfg.get_upload_access_code()
            if not expected_code:
                raise HTTPException(
                    status_code=503,
                    detail="Upload access code is not configured on the server.",
                )
            provided_code = request.headers.get("x-upload-access-code", "").strip()
            if not provided_code or not hmac.compare_digest(provided_code, expected_code):
                raise HTTPException(
                    status_code=401,
                    detail="Invalid or missing upload access code.",
                )

        if app_cfg.generation_provider.strip().lower() != "mcpbytes":
            raise HTTPException(
                status_code=503,
                detail="Unsupported generation provider configured on the server.",
            )

        if not app_cfg.get_mcpbytes_api_key():
            raise HTTPException(
                status_code=503,
                detail="MCPBytes API key is not configured on the server.",
            )

        contents = await file.read()

        try:
            mime_type, ext, safe_filename = glb_service.validate_image_upload(
                contents,
                file.filename,
                file.content_type,
            )
        except ValidationError as exc:
            msg = str(exc)
            status_code = 413 if msg.startswith("File too large") else 400
            raise HTTPException(status_code=status_code, detail=msg) from exc

        photo_hash = hashlib.sha256(contents).hexdigest()
        size_mb = len(contents) / (1024 * 1024)
        log.info(
            "Upload received — %s (%.2f MB, %s) hash=%s...",
            safe_filename,
            size_mb,
            mime_type,
            photo_hash[:12],
        )

        # Cache hit — reuse existing validated GLB under a new task_id
        cached = task_service.get_completed_by_hash(photo_hash)
        if cached and cached.glb_url and glb_service.glb_exists(cached.glb_url):
            log.info("Cache hit for hash=%s — skipping MCPBytes API call", photo_hash[:12])
            cached_task_id = uuid.uuid4().hex
            task_service.create_task(
                task_id=cached_task_id,
                original_filename=safe_filename,
                photo_hash=photo_hash,
                status="completed",
                progress="Returned from cache (same photo processed before).",
                model_path=cached.model_path,
                glb_url=cached.glb_url,
            )
            return JSONResponse(
                content={
                    "success": True,
                    "task_id": cached_task_id,
                    "cached": True,
                    "message": "Cache hit. Poll /api/task/{task_id} for GLB URL.",
                },
                status_code=202,
            )

        unique_name = f"{uuid.uuid4().hex}{ext}"
        try:
            glb_service.save_upload(unique_name, contents)
        except (ValidationError, StorageError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        task_id = uuid.uuid4().hex
        idempotency_key = generation_service.new_idempotency_key()
        task_service.create_task(
            task_id=task_id,
            original_filename=safe_filename,
            photo_hash=photo_hash,
            status="queued",
            progress="Waiting in queue...",
            idempotency_key=idempotency_key,
        )

        log.info("New task created — id=%s file=%s", task_id[:8], unique_name)
        generation_service.start_generation(
            task_id=task_id,
            image_bytes=contents,
            filename=safe_filename,
            content_type=mime_type,
            idempotency_key=idempotency_key,
        )

        return JSONResponse(
            content={
                "success": True,
                "task_id": task_id,
                "image_filename": unique_name,
                "message": "Upload OK — 3D generation started. Poll /api/task/{task_id}.",
            },
            status_code=202,
        )

    @application.get("/api/task/{task_id}")
    async def get_task_status(request: Request, task_id: str):
        task_service: TaskService = request.app.state.task_service
        task = task_service.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found.")
        return task.to_status_response()

    @application.get("/api/model")
    async def get_stub_model():
        return {
            "glb_url": "/static/sample.glb",
            "message": "Static placeholder model for development.",
        }

    return application


app = create_app()
