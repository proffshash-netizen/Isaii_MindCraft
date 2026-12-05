"""
SnapTo3D — FastAPI Backend
Accepts product image uploads, submits asynchronous 3D generation tasks to
the official Tripo Developer API v3, polls status, validates & stores GLBs,
and serves generated models to the Next.js + Three.js frontend.
"""

from contextlib import asynccontextmanager
import hashlib
import logging
import sys
from typing import Optional
import uuid

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from config.settings import Settings, get_settings
from services.generation_service import GenerationService
from services.glb_service import GlbService, StorageError, ValidationError
from services.task_service import TaskService
from services.tripo_client import TripoClient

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

APP_VERSION = "1.0.0"


def create_app(
    settings: Optional[Settings] = None,
    tripo_client: Optional[TripoClient] = None,
) -> FastAPI:
    cfg = settings or get_settings()
    cfg.ensure_directories()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        task_service = TaskService(cfg.database_path)
        interrupted = task_service.mark_interrupted_tasks()
        if interrupted:
            log.warning("Marked %d interrupted task(s) from previous run as failed", interrupted)

        glb_service = GlbService(cfg.static_dir, max_file_size_mb=cfg.max_file_size_mb)
        client = tripo_client or TripoClient(cfg)
        generation_service = GenerationService(cfg, task_service, glb_service, client)

        application.state.settings = cfg
        application.state.task_service = task_service
        application.state.glb_service = glb_service
        application.state.tripo_client = client
        application.state.generation_service = generation_service

        log.info("SnapTo3D backend started (Tripo API v3, model=%s)", cfg.tripo_model_version)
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
    async def health():
        return {"status": "ok", "service": "SnapTo3D API", "version": APP_VERSION}

    @application.post("/api/upload")
    async def upload_image(request: Request, file: UploadFile = File(...)):
        app_cfg: Settings = request.app.state.settings
        task_service: TaskService = request.app.state.task_service
        glb_service: GlbService = request.app.state.glb_service
        generation_service: GenerationService = request.app.state.generation_service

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

        if not app_cfg.get_tripo_api_key():
            raise HTTPException(
                status_code=503,
                detail="Tripo API key is not configured on the server.",
            )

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
            log.info("Cache hit for hash=%s — skipping Tripo API call", photo_hash[:12])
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
        task_service.create_task(
            task_id=task_id,
            original_filename=safe_filename,
            photo_hash=photo_hash,
            status="queued",
            progress="Waiting in queue...",
        )

        log.info("New task created — id=%s file=%s", task_id[:8], unique_name)
        generation_service.start_generation(
            task_id=task_id,
            image_bytes=contents,
            filename=safe_filename,
            content_type=mime_type,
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
