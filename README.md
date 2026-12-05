# SnapTo3D

**Turn a single product photo into an interactive 3D GLB model — right in the browser.**

## Architecture

- **Frontend (Vercel)**: Next.js 15, React 19, Three.js (`frontend/`). Proxies `/api/*` and `/static/*` to the backend via `BACKEND_URL` in `next.config.ts`.
- **Backend (Separate Docker Host — Render / Railway / Fly.io)**: Python FastAPI (`backend/`) handling image validation, Tripo Developer API v3 calls, SQLite task persistence, and GLB validation/storage.

## Local Development

### 1. Backend
```bash
cd backend
cp .env.example .env   # Add your TRIPO_API_KEY
uv sync
uv run uvicorn main:app --host 0.0.0.0 --port 8000
```

### 2. Frontend
```bash
cd frontend
npm install
npm run dev
```

Open [http://localhost:3000](http://localhost:3000).

## Vercel + Backend Deployment

1. **Deploy Backend (`backend/Dockerfile`)** to **Render** (Web Service with Persistent Disk mounted at `/app/data` and `/app/static/generated`), **Railway**, or **Fly.io**:
   - Set `TRIPO_API_KEY` (required)
   - Set `FRONTEND_ORIGIN` to your Vercel URL (e.g. `https://snapto3d.vercel.app`)
   - Set `ENABLE_HSTS=true`
2. **Deploy Frontend (`frontend/`)** to **Vercel**:
   - Set Root Directory to `frontend`
   - Set `BACKEND_URL` to your deployed backend URL (e.g. `https://snapto3d-api.onrender.com`)
   - Never add `TRIPO_API_KEY` to Vercel environment variables.
