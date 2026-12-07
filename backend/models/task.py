"""
Task domain models and status mapping.
"""

from dataclasses import dataclass
from typing import Literal, Optional

TaskStatus = Literal[
    "queued",
    "processing",
    "downloading",
    "completed",
    "failed",
    "cancelled",
]

FrontendTaskStatus = Literal["queued", "processing", "done", "failed"]

TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset({"completed", "failed", "cancelled"})


def to_frontend_status(status: TaskStatus) -> FrontendTaskStatus:
    """
    Map internal application task status to the frontend's expected wire status:
    - queued -> queued
    - processing, downloading -> processing
    - completed -> done
    - failed, cancelled -> failed
    """
    if status == "queued":
        return "queued"
    if status in ("processing", "downloading"):
        return "processing"
    if status == "completed":
        return "done"
    return "failed"


@dataclass
class TaskRecord:
    task_id: str
    original_filename: str
    photo_hash: str
    status: TaskStatus = "queued"
    progress: str = "Waiting in queue..."
    tripo_task_id: Optional[str] = None
    provider_job_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    model_path: Optional[str] = None
    glb_url: Optional[str] = None
    error: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    completed_at: Optional[str] = None

    def to_status_response(self) -> dict:
        """
        Build the GET /api/task/{task_id} response preserving the frontend contract.
        Never exposes internal filesystem paths or credentials.
        """
        wire_status = to_frontend_status(self.status)
        response: dict = {
            "task_id": self.task_id,
            "status": wire_status,
            "stage": self.status,
            "progress": self.progress,
        }
        if wire_status == "done" and self.glb_url:
            response["glb_url"] = self.glb_url
        elif wire_status == "failed":
            response["error"] = self.error or (
                "Task was cancelled." if self.status == "cancelled" else "3D generation failed."
            )
        return response
