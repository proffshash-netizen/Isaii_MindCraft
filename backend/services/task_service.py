"""
SQLite-backed task persistence service.
Ensures task history, idempotency keys, and provider job IDs survive backend restarts.
"""

from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import threading
from typing import List, Optional

from models.task import TERMINAL_STATUSES, TaskRecord, TaskStatus

_TASK_ID_RE = re.compile(r"^[a-f0-9]{32}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_valid_task_id(task_id: str) -> bool:
    return bool(_TASK_ID_RE.match(task_id))


class TaskService:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    tripo_task_id TEXT,
                    provider_job_id TEXT,
                    idempotency_key TEXT,
                    original_filename TEXT NOT NULL,
                    photo_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress TEXT NOT NULL,
                    model_path TEXT,
                    glb_url TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "provider_job_id" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN provider_job_id TEXT;")
            if "idempotency_key" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN idempotency_key TEXT;")

            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_photo_hash ON tasks(photo_hash);"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            task_id=row["task_id"],
            tripo_task_id=row["tripo_task_id"],
            provider_job_id=row["provider_job_id"],
            idempotency_key=row["idempotency_key"],
            original_filename=row["original_filename"],
            photo_hash=row["photo_hash"],
            status=row["status"],
            progress=row["progress"],
            model_path=row["model_path"],
            glb_url=row["glb_url"],
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    def create_task(
        self,
        task_id: str,
        original_filename: str,
        photo_hash: str,
        status: TaskStatus = "queued",
        progress: str = "Waiting in queue...",
        model_path: Optional[str] = None,
        glb_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        provider_job_id: Optional[str] = None,
    ) -> TaskRecord:
        now = _utc_now_iso()
        completed_at = now if status in TERMINAL_STATUSES else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, tripo_task_id, provider_job_id, idempotency_key,
                    original_filename, photo_hash, status, progress,
                    model_path, glb_url, error, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    provider_job_id,
                    provider_job_id,
                    idempotency_key,
                    original_filename,
                    photo_hash,
                    status,
                    progress,
                    model_path,
                    glb_url,
                    None,
                    now,
                    now,
                    completed_at,
                ),
            )
        return TaskRecord(
            task_id=task_id,
            tripo_task_id=provider_job_id,
            provider_job_id=provider_job_id,
            idempotency_key=idempotency_key,
            original_filename=original_filename,
            photo_hash=photo_hash,
            status=status,
            progress=progress,
            model_path=model_path,
            glb_url=glb_url,
            error=None,
            created_at=now,
            updated_at=now,
            completed_at=completed_at,
        )

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        if not is_valid_task_id(task_id):
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def get_completed_by_hash(self, photo_hash: str) -> Optional[TaskRecord]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE photo_hash = ? AND status = 'completed' AND glb_url IS NOT NULL
                ORDER BY completed_at DESC
                LIMIT 1
                """,
                (photo_hash,),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def update_task(
        self,
        task_id: str,
        *,
        status: Optional[TaskStatus] = None,
        progress: Optional[str] = None,
        tripo_task_id: Optional[str] = None,
        provider_job_id: Optional[str] = None,
        model_path: Optional[str] = None,
        glb_url: Optional[str] = None,
        error: Optional[str] = None,
    ) -> Optional[TaskRecord]:
        with self._lock:
            current = self.get_task(task_id)
            if current is None:
                return None

            if current.status in TERMINAL_STATUSES and status is not None and status != current.status:
                return current

            new_status = status if status is not None else current.status
            now = _utc_now_iso()
            completed_at = current.completed_at
            if new_status in TERMINAL_STATUSES and completed_at is None:
                completed_at = now

            resolved_job_id = (
                provider_job_id
                if provider_job_id is not None
                else (tripo_task_id if tripo_task_id is not None else current.provider_job_id)
            )

            self._conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    progress = ?,
                    tripo_task_id = ?,
                    provider_job_id = ?,
                    model_path = ?,
                    glb_url = ?,
                    error = ?,
                    updated_at = ?,
                    completed_at = ?
                WHERE task_id = ?
                """,
                (
                    new_status,
                    progress if progress is not None else current.progress,
                    resolved_job_id,
                    resolved_job_id,
                    model_path if model_path is not None else current.model_path,
                    glb_url if glb_url is not None else current.glb_url,
                    error if error is not None else current.error,
                    now,
                    completed_at,
                    task_id,
                ),
            )
            return self.get_task(task_id)

    def get_recoverable_tasks(self) -> List[TaskRecord]:
        """Return non-terminal tasks that already have a persisted provider_job_id."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE status IN ('queued', 'processing', 'downloading')
                  AND provider_job_id IS NOT NULL
                  AND TRIM(provider_job_id) != ''
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def mark_interrupted_tasks(self) -> int:
        """
        Mark non-terminal tasks WITHOUT a provider_job_id as failed on startup.
        Tasks WITH a provider_job_id are resumed via polling instead of being failed.
        """
        now = _utc_now_iso()
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    error = 'Backend restarted before provider job was created.',
                    progress = 'Failed: backend restarted.',
                    updated_at = ?,
                    completed_at = ?
                WHERE status IN ('queued', 'processing', 'downloading')
                  AND (provider_job_id IS NULL OR TRIM(provider_job_id) = '')
                """,
                (now, now),
            )
            return cursor.rowcount
