"""
Generation workflow coordinator.
Manages concurrent user tasks, Tripo API lifecycle, polling, GLB download/validation,
and persistent state updates.
"""

import asyncio
import logging
import time
from typing import Dict

from config.settings import Settings
from models.task import TaskRecord
from services.glb_service import GlbService, StorageError, ValidationError
from services.task_service import TaskService
from services.tripo_client import (
    TripoAPIError,
    TripoClient,
    TripoError,
    TripoRateLimitError,
    TripoTimeoutError,
    TripoTransientError,
)

log = logging.getLogger("snapto3d.generation")


class GenerationService:
    def __init__(
        self,
        settings: Settings,
        task_service: TaskService,
        glb_service: GlbService,
        tripo_client: TripoClient,
    ) -> None:
        self._settings = settings
        self._tasks = task_service
        self._glb = glb_service
        self._tripo = tripo_client
        self._active_jobs: Dict[str, asyncio.Task] = {}

    def start_generation(
        self,
        task_id: str,
        image_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> asyncio.Task:
        """
        Schedule a background generation job for `task_id`.
        Each task runs independently so concurrent users do not cancel or overwrite each other.
        """
        job = asyncio.create_task(
            self._run_workflow(task_id, image_bytes, filename, content_type),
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
    ) -> None:
        try:
            self._tasks.update_task(
                task_id,
                status="processing",
                progress="Uploading image to Tripo...",
            )
            log.info("[task:%s] Uploading image to Tripo", task_id[:8])
            upload_bytes, upload_mime, upload_name = self._glb.normalize_for_tripo(
                image_bytes, content_type, filename
            )
            file_token = await self._tripo.upload_image(upload_bytes, upload_name, upload_mime)

            self._tasks.update_task(
                task_id,
                status="processing",
                progress="Submitting 3D generation task...",
            )
            tripo_task_id = await self._tripo.create_image_to_model_task(file_token)
            self._tasks.update_task(
                task_id,
                tripo_task_id=tripo_task_id,
                status="queued",
                progress="Task queued on Tripo...",
            )
            log.info("[task:%s] Submitted Tripo task %s", task_id[:8], tripo_task_id)

            model_url = await self._poll_until_complete(task_id, tripo_task_id)

            self._tasks.update_task(
                task_id,
                status="downloading",
                progress="Downloading generated GLB model...",
            )
            log.info("[task:%s] Downloading GLB from Tripo", task_id[:8])
            glb_bytes = await self._tripo.download_glb(model_url)

            model_path, glb_url = self._glb.save_glb(task_id, glb_bytes)
            self._tasks.update_task(
                task_id,
                status="completed",
                model_path=model_path,
                glb_url=glb_url,
                progress=f"Done — {len(glb_bytes) / 1024:.0f} KB GLB ready",
            )
            log.info("[task:%s] Completed (%d bytes)", task_id[:8], len(glb_bytes))

        except asyncio.CancelledError:
            # Local cancellation does not cancel remote Tripo work; record accurately.
            self._tasks.update_task(
                task_id,
                status="cancelled",
                error="Generation task was cancelled on server shutdown.",
                progress="Cancelled.",
            )
            raise
        except (TripoError, ValidationError, StorageError) as exc:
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

    async def _poll_until_complete(self, task_id: str, tripo_task_id: str) -> str:
        deadline = time.monotonic() + self._settings.tripo_generation_timeout_seconds
        consecutive_errors = 0

        while True:
            if time.monotonic() >= deadline:
                raise TripoTimeoutError(
                    f"3D generation timed out after {int(self._settings.tripo_generation_timeout_seconds)}s."
                )

            await asyncio.sleep(self._settings.tripo_poll_interval_seconds)

            try:
                info = await self._tripo.get_task_status(tripo_task_id)
                consecutive_errors = 0
            except (TripoTransientError, TripoRateLimitError, TripoTimeoutError) as exc:
                consecutive_errors += 1
                log.warning(
                    "[task:%s] Transient poll error (%d/%d): %s",
                    task_id[:8],
                    consecutive_errors,
                    self._settings.tripo_max_poll_errors,
                    exc,
                )
                if consecutive_errors >= self._settings.tripo_max_poll_errors:
                    raise
                continue

            if info.status == "queued":
                self._tasks.update_task(
                    task_id,
                    status="queued",
                    progress="Waiting in Tripo queue...",
                )
            elif info.status == "running":
                pct = f" ({info.progress}%)" if info.progress is not None else ""
                self._tasks.update_task(
                    task_id,
                    status="processing",
                    progress=f"Generating 3D model{pct}...",
                )
            elif info.status == "success":
                if not info.model_url:
                    raise TripoAPIError("Tripo task succeeded but returned no model_url.")
                return info.model_url
            elif info.status == "failed":
                detail = info.error_message or "Remote 3D generation failed."
                raise TripoAPIError(detail)
            elif info.status == "cancelled":
                self._tasks.update_task(
                    task_id,
                    status="cancelled",
                    error="Remote Tripo generation task was cancelled.",
                    progress="Cancelled.",
                )
                raise TripoAPIError("Remote Tripo generation task was cancelled.")

    def get_task(self, task_id: str) -> TaskRecord | None:
        return self._tasks.get_task(task_id)
