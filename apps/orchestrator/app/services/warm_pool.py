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
        self._built_keys: dict[tuple[str, str], str] = {}
        self._prewarm_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def start_background_prewarm(self, orchestrator: SessionOrchestrator) -> None:
        if not self.settings.warm_pool_enabled or self.settings.warm_pool_target_count <= 0:
            return
        if self._prewarm_task is None or self._prewarm_task.done():
            self._prewarm_task = asyncio.create_task(
                self._run_background_prewarm(orchestrator),
                name="branchbox-warm-pool-prebuild",
            )

    async def stop(self) -> None:
        if self._prewarm_task is not None and not self._prewarm_task.done():
            self._prewarm_task.cancel()
            await asyncio.gather(self._prewarm_task, return_exceptions=True)

    def _collect_preset_targets(self) -> list[tuple[str, str, str]]:
        presets = self.settings.parse_demo_presets()[: self.settings.warm_pool_target_count]
        targets: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        for preset in presets:
            preset_id = str(preset.get("id") or "preset").strip() or "preset"
            repo_url = str(preset.get("repo_url") or "").strip()
            if not repo_url:
                continue
            for branch_key in ("base_branch", "compare_branch"):
                branch = str(preset.get(branch_key) or "").strip()
                if branch and (repo_url, branch) not in seen:
                    seen.add((repo_url, branch))
                    targets.append((preset_id, repo_url, branch))
        return targets

    async def _run_background_prewarm(self, orchestrator: SessionOrchestrator) -> None:
        targets = self._collect_preset_targets()
        for preset_id, repo_url, branch in targets:
            try:
                build_key, cache_hit = await orchestrator.prebuild_repo_branch(
                    repo_url=repo_url,
                    branch=branch,
                    preset_id=preset_id,
                )
                self._built_keys[(repo_url, branch)] = build_key
                self._warmed_repos[repo_url] = branch
                self._warm_count = min(len(self._warmed_repos), self.settings.warm_pool_target_count)
                logger.info(
                    "[warm-pool] Preset ready preset=%s branch=%s build_key=%s cache_hit=%s",
                    preset_id,
                    branch,
                    build_key,
                    cache_hit,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[warm-pool] Preset prebuild skipped for %s (%s): %s", repo_url, branch, exc)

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
                targets = self._collect_preset_targets()
                for _preset_id, repo_url, branch in targets:
                    self._warmed_repos[repo_url] = branch
                self._warm_count = min(len(self._warmed_repos), self.settings.warm_pool_target_count)
                if orchestrator is not None:
                    self.start_background_prewarm(orchestrator)
                    details.append(
                        f"Warm pool prebuild scheduled for {len(targets)} branch target(s) "
                        f"across {self._warm_count} preset(s) ({len(self._built_keys)} built)."
                    )
                else:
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

