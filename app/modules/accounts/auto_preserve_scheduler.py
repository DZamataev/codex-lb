from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from app.core.scheduling.leader_election_handle import get_leader_election as _get_leader_election
from app.core.scheduling.task_shutdown import stop_task_after_grace
from app.modules.accounts.auto_preserve import run_auto_preserve_pass

logger = logging.getLogger(__name__)

# Fixed tick, not a setting: enablement is the per-account flag, and a minute
# is short against the 24h window and the 20-fault floor.
AUTO_PRESERVE_INTERVAL_SECONDS = 60


@dataclass(slots=True)
class AccountAutoPreserveScheduler:
    """Always-on tick running the leader-gated auto-preserve pass."""

    interval_seconds: int
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if not self._task:
            return
        self._stop.set()
        await stop_task_after_grace(self._task)
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            await self._evaluate_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _evaluate_once(self) -> None:
        await _get_leader_election().run_if_leader(self._evaluate_as_leader)

    async def _evaluate_as_leader(self) -> None:
        async with self._lock:
            try:
                await run_auto_preserve_pass()
            except Exception:
                logger.exception("Account auto-preserve pass failed")


def build_account_auto_preserve_scheduler() -> AccountAutoPreserveScheduler:
    return AccountAutoPreserveScheduler(interval_seconds=AUTO_PRESERVE_INTERVAL_SECONDS)
