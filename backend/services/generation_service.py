"""
Generation workflow coordinator for MCPBytes REST API v1.
Manages bounded concurrent jobs, idempotency keys, pre-signed uploads,
polling, GLB download/validation, and persistent SQLite state updates.
"""

import asyncio
import logging
import time
from typing import Dict, Optional
import uuid

from config.settings import Settings
from models.task import TaskRecord
from services.glb_service import GlbService, StorageError, ValidationError
from services.mcpbytes_client import (
    MCPBytesAPIError,
    MCPBytesClient,
    MCPBytesError,
    MCPBytesRateLimitError,
    MCPBytesTimeoutError,
    MCPBytesTransientError,
)
from services.task_service import TaskService

log = logging.getLogger("snapto3d.generation")


class GenerationService:
    def __init__(
        self,
        settings: Settings,
        task_service: TaskService,
        glb_service: GlbService,
        provider_client: MCPBytesClient,
    ) -> None:
        self._settings = settings
        self._tasks = task_service
        self._glb = glb_service
        self._client = provider_client
        self._active_jobs: Dict[str, asyncio.Task] = {}
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_jobs)

    def start_generation(
        self,
        task_id: str,
        image_bytes: bytes,
        filename: str,
        content_type: str,
        idempotency_key: str,
    ) -> asyncio.Task:
        """
        Schedule a background generation job for `task_id` with bounded concurrency.
        """
        job = asyncio.create_task(
            self._run_workflow(task_id, image_bytes, filename, content_type, idempotency_key),
            name=f"gen-{task_id[:8]}",
        )
        self._active_jobs[task_id] = job
        job.add_done_callback(lambda _: self._active_jobs.pop(task_id, None))
        return job

    async def shutdown(self) -> None:
        jobs = list(self._active_jobs.values())
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def _run_workflow(
        self,
        task_id: str,
        image_bytes: bytes,
        filename: str,
        content_type: str,
        idempotency_key: str,
    ) -> None:
        try:
            async with self._semaphore:
                self._tasks.update_task(
                    task_id,
                    status="processing",
                    progress="Creating upload slot...",
                )
                upload_bytes, upload_mime, upload_name = self._glb.normalize_for_provider(
                    image_bytes, content_type, filename
                )
                upload_id, upload_url = await self._client.create_upload(upload_name)

                self._tasks.update_task(
                    task_id,
                    status="processing",
                    progress="Uploading image to provider storage...",
                )
                await self._client.upload_binary(upload_url, upload_bytes, upload_mime)

                self._tasks.update_task(
                    task_id,
                    status="processing",
                    progress="Submitting 3D generation job...",
                )
                job_id = await self._client.create_generation_job(upload_id, idempotency_key)
                self._tasks.update_task(
                    task_id,
                    provider_job_id=job_id,
                    status="queued",
                    progress="Job queued on MCPBytes...",
                )
                log.info("[task:%s] Submitted MCPBytes job %s", task_id[:8], job_id)

                await self._complete_from_job(task_id, job_id)

        except asyncio.CancelledError:
            self._tasks.update_task(
                task_id,
                status="cancelled",
                error="Generation task was cancelled on server shutdown.",
                progress="Cancelled.",
            )
            raise
        except (MCPBytesError, ValidationError, StorageError) as exc:
            self._tasks.update_task(
                task_id,
                status="failed",
                error=str(exc),
                progress=f"Failed: {exc}",
            )
            log.error("[task:%s] Failed — %s", task_id[:8], exc)
        except Exception:
            self._tasks.update_task(
                task_id,
                status="failed",
                error="Unexpected internal error during 3D generation.",
                progress="Failed: internal error.",
            )
            log.exception("[task:%s] Unexpected error during generation", task_id[:8])

    def resume_task(self, task: TaskRecord) -> Optional[asyncio.Task]:
        """
        Resume polling an existing provider_job_id after a backend restart.
        Never creates a new upload or generation job.
        """
        if not task.provider_job_id:
            return None
        if task.task_id in self._active_jobs:
            return self._active_jobs[task.task_id]
        job = asyncio.create_task(
            self._resume_workflow(task.task_id, task.provider_job_id),
            name=f"resume-{task.task_id[:8]}",
        )
        self._active_jobs[task.task_id] = job
        job.add_done_callback(lambda _: self._active_jobs.pop(task.task_id, None))
        return job

    async def _resume_workflow(self, task_id: str, job_id: str) -> None:
        try:
            async with self._semaphore:
                log.info("[task:%s] Resuming polling for MCPBytes job %s", task_id[:8], job_id)
                await self._complete_from_job(task_id, job_id)
        except asyncio.CancelledError:
            self._tasks.update_task(
                task_id,
                status="cancelled",
                error="Generation task was cancelled on server shutdown.",
                progress="Cancelled.",
            )
            raise
        except (MCPBytesError, ValidationError, StorageError) as exc:
            self._tasks.update_task(
                task_id,
                status="failed",
                error=str(exc),
                progress=f"Failed: {exc}",
            )
            log.error("[task:%s] Resumed job failed — %s", task_id[:8], exc)
        except Exception:
            self._tasks.update_task(
                task_id,
                status="failed",
                error="Unexpected internal error during 3D generation.",
                progress="Failed: internal error.",
            )
            log.exception("[task:%s] Unexpected error resuming job", task_id[:8])

    async def _complete_from_job(self, task_id: str, job_id: str) -> None:
        model_url = await self._poll_until_complete(task_id, job_id)

        self._tasks.update_task(
            task_id,
            status="downloading",
            progress="Downloading generated GLB model...",
        )
        glb_bytes = await self._client.download_glb(model_url)

        model_path, glb_url = self._glb.save_glb(task_id, glb_bytes)
        self._tasks.update_task(
            task_id,
            status="completed",
            model_path=model_path,
            glb_url=glb_url,
            progress=f"Done — {len(glb_bytes) / 1024:.0f} KB GLB ready",
        )
        log.info("[task:%s] Completed (%d bytes)", task_id[:8], len(glb_bytes))

    async def _poll_until_complete(self, task_id: str, job_id: str) -> str:
        deadline = time.monotonic() + self._settings.mcpbytes_generation_timeout_seconds
        consecutive_errors = 0

        while True:
            if time.monotonic() >= deadline:
                raise MCPBytesTimeoutError(
                    f"3D generation timed out after {int(self._settings.mcpbytes_generation_timeout_seconds)}s."
                )

            await asyncio.sleep(self._settings.mcpbytes_poll_interval_seconds)

            try:
                info = await self._client.get_job_status(job_id)
                consecutive_errors = 0
            except (MCPBytesTransientError, MCPBytesRateLimitError, MCPBytesTimeoutError) as exc:
                consecutive_errors += 1
                log.warning(
                    "[task:%s] Transient poll error (%d/%d): %s",
                    task_id[:8],
                    consecutive_errors,
                    self._settings.mcpbytes_max_poll_errors,
                    exc,
                )
                if consecutive_errors >= self._settings.mcpbytes_max_poll_errors:
                    raise
                continue

            if info.status == "queued":
                self._tasks.update_task(
                    task_id,
                    status="queued",
                    progress="Waiting in MCPBytes queue...",
                )
            elif info.status == "running":
                pct = f" ({info.progress}%)" if info.progress is not None else ""
                self._tasks.update_task(
                    task_id,
                    status="processing",
                    progress=f"Generating 3D model{pct}...",
                )
            elif info.status == "succeeded":
                if not info.model_url:
                    raise MCPBytesAPIError("MCPBytes job succeeded but model.glb URL was missing.")
                return info.model_url
            elif info.status == "failed":
                detail = info.error_message or "Remote 3D generation failed."
                raise MCPBytesAPIError(detail)
            elif info.status == "expired":
                raise MCPBytesAPIError("Remote 3D generation job expired before completion.")

    def get_task(self, task_id: str) -> TaskRecord | None:
        return self._tasks.get_task(task_id)

    @staticmethod
    def new_idempotency_key() -> str:
        return uuid.uuid4().hex
