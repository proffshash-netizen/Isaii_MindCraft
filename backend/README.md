# SnapTo3D Backend

FastAPI backend for SnapTo3D, integrated with the official **Tripo Developer API v3** (`https://openapi.tripo3d.ai/v3`).

## Architecture

- `main.py` — FastAPI app factory, security headers, CORS, static asset serving, and `/api/*` routes.
- `config/settings.py` — Environment configuration (`TRIPO_API_KEY`, timeouts, model version, storage paths).
- `models/task.py` — Task domain model and frontend-compatible status mapping.
- `services/tripo_client.py` — Async HTTP client for Tripo API v3 (`/files`, `/generation/image-to-model`, `/tasks/{task_id}`, and GLB download).
- `services/generation_service.py` — Per-task async workflow orchestration, polling, error handling, and GLB storage.
- `services/task_service.py` — SQLite-backed persistent task store.
- `services/glb_service.py` — Image upload magic-byte validation, WebP-to-PNG normalization, GLB validation, and atomic local storage.

## Local Development

1. Copy `.env.example` to `.env` and set `TRIPO_API_KEY`.
2. Sync dependencies and start the server:

```bash
cd backend
uv sync
uv run uvicorn main:app --host 0.0.0.0 --port 8000
```

## Run Tests (Mocked — No Live Tripo Credits Used)

```bash
cd backend
uv run python -m pytest -v
```

## Production Hosting Notes

- Deploy using the included `Dockerfile` on **Render**, **Railway**, or **Fly.io**.
- Mount a **persistent disk** at `/app/data` (for SQLite) and `/app/static/generated` (for GLB assets), **or** upgrade `TaskService` to managed PostgreSQL + S3/R2 object storage if running multiple stateless replicas.
