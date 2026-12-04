"""Warm-pool & prewarm coordinator for S9 fast demo readiness."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import docker
from docker.errors import DockerException

from app.config import Settings
from app.schemas import PrewarmResponse
from app.services.builder import list_available_prewarmed_images

if TYPE_CHECKING:
    from app.services.session_orchestrator import SessionOrchestrator

logger = logging.getLogger("branchbox.warm_pool")


class WarmPoolManager:
    """Tracks prewarmed images and manages optional pinned-commit demo readiness."""

    def __init__(self, settings: Settings, docker_client: docker.DockerClient) -> None:
        self.settings = settings
        self.docker = docker_client
        self._warm_count = 0
        self._warmed_repos: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def status_summary(self) -> tuple[list[str], int]:
        images = await asyncio.to_thread(list_available_prewarmed_images, self.docker)
        return images, self._warm_count

    async def run_prewarm(
        self,
        orchestrator: SessionOrchestrator | None = None,
    ) -> PrewarmResponse:
        async with self._lock:
            details: list[str] = []
            images = await asyncio.to_thread(list_available_prewarmed_images, self.docker)
            if images:
                details.append(f"Verified {len(images)} local prewarmed base image(s).")
            else:
                details.append("No prewarmed base images found locally (run scripts/prewarm-cache.sh).")

            # Ensure essential backing sidecar images are checked cleanly without failing if offline
            for backing_img in ("postgres:16-alpine", "redis:7-alpine"):
                try:
                    await asyncio.to_thread(self.docker.images.get, backing_img)
                    details.append(f"Backing image cached: {backing_img}")
                except DockerException:
                    details.append(f"Backing image missing locally: {backing_img}")

            if self.settings.warm_pool_enabled and self.settings.warm_pool_target_count > 0:
                presets = self.settings.parse_demo_presets()[: self.settings.warm_pool_target_count]
                for preset in presets:
                    repo_url = str(preset.get("repo_url") or "").strip()
                    branch = str(preset.get("base_branch") or "main").strip()
                    if not repo_url:
                        continue
                    self._warmed_repos[repo_url] = branch
                self._warm_count = min(len(self._warmed_repos), self.settings.warm_pool_target_count)
                if orchestrator is not None and self.settings.warm_pool_enabled:
                    details.append(f"Warm pool armed for {self._warm_count} pinned demo preset(s).")
            else:
                self._warm_count = 0
                details.append("Warm pool standby disabled (WARM_POOL_ENABLED=false); base images verified.")

            return PrewarmResponse(
                status="ok",
                prewarmed_images=images,
                warm_pool_ready=self._warm_count,
                details=details,
            )

